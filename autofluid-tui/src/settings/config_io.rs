use std::collections::HashMap;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

use super::{SettingsConfig, WorkstationConfig};

pub fn config_file_path() -> PathBuf {
    crate::utils::resolve_project_dir().join("autofluid_config.toml")
}

pub fn load_config() -> Result<SettingsConfig, String> {
    let path = config_file_path();
    if !path.exists() {
        let mut config = SettingsConfig::default();
        config.apply_derived_defaults();
        return Ok(config);
    }
    let contents = fs::read_to_string(&path).map_err(|e| format!("读取配置文件失败: {}", e))?;
    let mut config: SettingsConfig =
        toml::from_str(&contents).map_err(|e| format!("解析配置文件失败: {}", e))?;
    config.apply_derived_defaults();
    Ok(config)
}

fn strip_password_keys(value: &mut toml::Value) {
    match value {
        toml::Value::Table(table) => {
            table.remove("password");
            for (_, nested) in table.iter_mut() {
                strip_password_keys(nested);
            }
        }
        toml::Value::Array(items) => {
            for item in items {
                strip_password_keys(item);
            }
        }
        _ => {}
    }
}

const WORKSTATION_MODELED_KEYS: &[&str] = &[
    "id",
    "host",
    "port",
    "username",
    "auth_method",
    "key_filename",
    "password",
    "reachable_host",
    "reachable_port",
    "connectivity_mode",
    "working_dir",
    "scripts_dir",
    "ref_files_dir",
    "scdoc_dir",
    "msh_dir",
    "result_dir",
    "animation_dir",
    "flag_dir",
    "conda_env",
    "conda_exe",
    "fluent_path",
    "mpi_bin_dir",
    "postprocess_output_dir",
    "postprocess_animation_dir",
    "postprocess_metrics_dir",
    "notes",
];

fn strip_modeled_workstation_keys(value: &mut toml::Value) {
    let Some(table) = value.as_table_mut() else {
        return;
    };
    let Some(workstations) = table.get_mut("workstations").and_then(|v| v.as_array_mut()) else {
        return;
    };
    for item in workstations {
        if let Some(workstation) = item.as_table_mut() {
            for key in WORKSTATION_MODELED_KEYS {
                workstation.remove(*key);
            }
        }
    }
}

fn merge_preserving_unknown(old: &mut toml::Value, new: toml::Value) {
    match (old, new) {
        (toml::Value::Table(old_table), toml::Value::Table(new_table)) => {
            for (key, new_value) in new_table {
                if let Some(old_value) = old_table.get_mut(&key) {
                    merge_preserving_unknown(old_value, new_value);
                } else {
                    old_table.insert(key, new_value);
                }
            }
        }
        (toml::Value::Array(old_items), toml::Value::Array(new_items)) => {
            let mut merged = Vec::with_capacity(new_items.len());
            for (index, new_item) in new_items.into_iter().enumerate() {
                if let Some(old_item) = old_items.get_mut(index) {
                    merge_preserving_unknown(old_item, new_item);
                    merged.push(old_item.clone());
                } else {
                    merged.push(new_item);
                }
            }
            *old_items = merged;
        }
        (old_value, new_value) => *old_value = new_value,
    }
}

fn merge_config_toml(existing: Option<&str>, config: &SettingsConfig) -> Result<String, String> {
    let mut value = toml::Value::try_from(config).map_err(|e| format!("序列化配置失败: {}", e))?;
    if let Some(existing) = existing {
        if let Ok(mut old_value) = existing.parse::<toml::Value>() {
            // 密码只存 .env，不能在 TOML 里被“未知字段保留”重新带回来。
            strip_password_keys(&mut old_value);
            // 已建模的工作站字段以新值为准，清空的字段不能从旧文件回填。
            strip_modeled_workstation_keys(&mut old_value);
            // 保留 Python 支持但 Rust 结构体未建模的字段/旧段。
            merge_preserving_unknown(&mut old_value, value);
            value = old_value;
        }
    }
    toml::to_string_pretty(&value).map_err(|e| format!("序列化配置失败: {}", e))
}

pub fn save_config(config: &SettingsConfig) -> Result<(), String> {
    let path = config_file_path();
    let existing = fs::read_to_string(&path).ok();
    let toml_str = merge_config_toml(existing.as_deref(), config)?;

    let tmp_path = path.with_extension("toml.tmp");
    let mut file =
        fs::File::create(&tmp_path).map_err(|e| format!("创建临时配置文件失败: {}", e))?;
    file.write_all(toml_str.as_bytes())
        .map_err(|e| format!("写入配置文件失败: {}", e))?;
    file.sync_all()
        .map_err(|e| format!("同步配置文件失败: {}", e))?;
    drop(file);
    replace_file(&tmp_path, &path)?;
    Ok(())
}

#[cfg(target_os = "windows")]
fn replace_file(tmp_path: &Path, path: &Path) -> Result<(), String> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Storage::FileSystem::{
        MoveFileExW, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH,
    };

    let tmp_wide: Vec<u16> = tmp_path.as_os_str().encode_wide().chain([0]).collect();
    let path_wide: Vec<u16> = path.as_os_str().encode_wide().chain([0]).collect();
    let result = unsafe {
        MoveFileExW(
            tmp_wide.as_ptr(),
            path_wide.as_ptr(),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
    };
    if result == 0 {
        Err(format!(
            "替换配置文件失败: {}",
            std::io::Error::last_os_error()
        ))
    } else {
        Ok(())
    }
}

#[cfg(not(target_os = "windows"))]
fn replace_file(tmp_path: &Path, path: &Path) -> Result<(), String> {
    fs::rename(tmp_path, path).map_err(|e| format!("替换配置文件失败: {}", e))
}

pub fn env_file_path() -> PathBuf {
    crate::utils::resolve_project_dir().join(".env")
}

fn read_env_values() -> HashMap<String, String> {
    let path = env_file_path();
    if !path.exists() {
        return HashMap::new();
    }
    match fs::read_to_string(&path) {
        Ok(contents) => crate::utils::parse_env_content(&contents)
            .into_iter()
            .collect(),
        Err(_) => HashMap::new(),
    }
}

fn workstation_password_env_key(workstation: &WorkstationConfig) -> String {
    let token = crate::utils::workstation_env_token(&workstation.id);
    format!("AUTOFLUID_{token}_SSH_PASSWORD")
}

fn legacy_workstation_password_env_key(workstation: &WorkstationConfig) -> String {
    let token = crate::utils::workstation_env_token(&workstation.id);
    format!("AUTOFLUID_{token}_PASSWORD")
}

pub fn apply_env_passwords(config: &mut SettingsConfig) {
    let env_values = read_env_values();
    apply_env_password_values(config, &env_values);
}

fn apply_env_password_values(config: &mut SettingsConfig, env_values: &HashMap<String, String>) {
    if let Some(password) = env_values.get("AUTOFLUID_SSH_PASSWORD") {
        config.remote_config.password = password.clone();
    }
    for workstation in &mut config.workstations {
        let key = workstation_password_env_key(workstation);
        if let Some(password) = env_values.get(&key) {
            workstation.password = password.clone();
            // TOML 的 auth_method 是权威值；.env 只提供凭据。
            // 只有 TOML 未显式指定认证方式时才根据密码推断。
            if workstation.auth_method.trim().is_empty() {
                workstation.auth_method = if password.trim().is_empty() {
                    "none".to_string()
                } else {
                    "password".to_string()
                };
            } else if password.trim().is_empty()
                && workstation.auth_method.eq_ignore_ascii_case("password")
            {
                // 显式空密码表示该工作站无密码；不要覆盖 key 认证。
                workstation.auth_method = "none".to_string();
            }
        }
    }
}

fn remove_env_line(contents: &mut String, key: &str) {
    let prefix = format!("{key}=");
    let mut rebuilt = String::with_capacity(contents.len());

    for segment in contents.split_inclusive('\n') {
        let line = segment.trim_end_matches(['\r', '\n']);
        let candidate = line.trim_start();
        if candidate.starts_with(&prefix) && !candidate.starts_with('#') {
            continue;
        }
        rebuilt.push_str(segment);
    }

    *contents = rebuilt;
}

fn replace_or_append_env_line(contents: &mut String, key: &str, value: &str) {
    let prefix = format!("{key}=");
    let new_line = format!("{prefix}{value}");
    let mut replaced = false;
    let mut rebuilt = String::with_capacity(contents.len() + new_line.len() + 1);

    for segment in contents.split_inclusive('\n') {
        let line = segment.trim_end_matches(['\r', '\n']);
        let newline = &segment[line.len()..];
        let candidate = line.trim_start();
        if !replaced && candidate.starts_with(&prefix) && !candidate.starts_with('#') {
            rebuilt.push_str(&new_line);
            rebuilt.push_str(newline);
            replaced = true;
        } else {
            rebuilt.push_str(segment);
        }
    }

    if !replaced {
        if !rebuilt.is_empty() && !rebuilt.ends_with('\n') {
            rebuilt.push('\n');
        }
        rebuilt.push_str(&new_line);
        rebuilt.push('\n');
    }

    *contents = rebuilt;
}

pub fn write_env_passwords(config: &SettingsConfig) -> Result<(), String> {
    let path = env_file_path();
    let mut contents = if path.exists() {
        fs::read_to_string(&path).unwrap_or_default()
    } else {
        String::new()
    };

    replace_or_append_env_line(
        &mut contents,
        "AUTOFLUID_SSH_PASSWORD",
        &config.remote_config.password,
    );
    for workstation in &config.workstations {
        let legacy_key = legacy_workstation_password_env_key(workstation);
        remove_env_line(&mut contents, &legacy_key);
        let key = workstation_password_env_key(workstation);
        replace_or_append_env_line(&mut contents, &key, &workstation.password);
    }

    let mut file = fs::File::create(&path).map_err(|e| format!("写入 .env 文件失败: {}", e))?;
    file.write_all(contents.as_bytes())
        .map_err(|e| format!("写入 .env 文件失败: {}", e))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    fn cwd_lock() -> &'static Mutex<()> {
        &crate::TEST_ENV_LOCK
    }

    fn unique_temp_project_dir() -> PathBuf {
        std::env::temp_dir().join(format!(
            "autofluid-tui-config-{}",
            crate::generate_request_id()
        ))
    }

    #[test]
    fn load_config_finds_project_root_when_started_from_tui_subdirectory() {
        let _guard = cwd_lock().lock().expect("lock cwd");
        let project_dir = unique_temp_project_dir();
        let nested_dir = project_dir
            .join("autofluid-tui")
            .join("target")
            .join("release");
        std::fs::create_dir_all(&nested_dir).expect("create nested dir");
        std::fs::write(project_dir.join("start_daemon.py"), "").expect("write project marker");
        std::fs::write(
            project_dir.join("autofluid_config.toml"),
            r#"
[local_paths]
sw_exe = 'C:\AutoFluid\Test\SLDWORKS.exe'
sw_model = ''
excel = ''
step_dir = ''
sc_exe = ''
scdoc_dir = ''
"#,
        )
        .expect("write config");

        let previous_dir = std::env::current_dir().expect("current dir");
        std::env::set_current_dir(&nested_dir).expect("set nested cwd");
        let config = load_config();
        std::env::set_current_dir(previous_dir).expect("restore cwd");
        let config = config.expect("load config from project root");

        assert_eq!(config.local_paths.sw_exe, r"C:\AutoFluid\Test\SLDWORKS.exe");

        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn save_config_preserves_unmodelled_toml_keys() {
        let existing = r#"[local_paths]
sw_exe = 'C:\sw.exe'
sw_model = 'C:\model.SLDPRT'
excel = 'C:\model.xlsx'
step_dir = 'C:\step'
sc_exe = 'C:\sc.exe'
scdoc_dir = 'C:\scdoc'
sc_script = 'C:\custom_script.py'

[engine_config]
custom_legacy = 7

[solver]
solver_timeout = 10
solver_startup_timeout = 99
"#;
        let config = SettingsConfig::default();
        let contents = merge_config_toml(Some(existing), &config).expect("merge config");
        assert!(contents.contains("[engine_config]"));
        assert!(contents.contains("custom_legacy = 7"));
        assert!(contents.contains("solver_startup_timeout = 99"));
        assert!(contents.contains("sc_script ="));
    }

    #[test]
    fn save_config_clears_optional_workstation_fields() {
        let existing = r#"[[workstations]]
id = "ocar"
host = "100.116.62.77"
port = 22
username = "bh"
auth_method = "key"
reachable_host = "127.0.0.1"
reachable_port = 2222
connectivity_mode = "tailscale"
working_dir = 'D:\work'
scripts_dir = 'D:\scripts'
ref_files_dir = 'D:\refs'
scdoc_dir = 'D:\scdoc'
msh_dir = 'D:\msh'
result_dir = 'D:\case'
flag_dir = 'D:\flags'
conda_env = "pyfluent"
conda_exe = 'C:\conda.exe'
mpi_bin_dir = 'C:\mpi'
notes = "old note"
custom_unknown = "keep-me"
"#;
        let mut config = SettingsConfig::default();
        config.workstations = vec![WorkstationConfig {
            id: "ocar".to_string(),
            host: "100.116.62.77".to_string(),
            port: 22,
            username: "bh".to_string(),
            auth_method: "key".to_string(),
            working_dir: r"D:\work".to_string(),
            scripts_dir: r"D:\scripts".to_string(),
            ref_files_dir: r"D:\refs".to_string(),
            scdoc_dir: r"D:\scdoc".to_string(),
            msh_dir: r"D:\msh".to_string(),
            result_dir: r"D:\case".to_string(),
            flag_dir: r"D:\flags".to_string(),
            conda_env: "pyfluent".to_string(),
            conda_exe: r"C:\conda.exe".to_string(),
            mpi_bin_dir: r"C:\mpi".to_string(),
            ..Default::default()
        }];

        let contents = merge_config_toml(Some(existing), &config).expect("merge config");

        assert!(!contents.contains("reachable_host"));
        assert!(!contents.contains("reachable_port"));
        assert!(!contents.contains("connectivity_mode"));
        assert!(!contents.contains("old note"));
        assert!(contents.contains("custom_unknown = \"keep-me\""));
    }

    #[test]
    fn write_env_passwords_persists_per_workstation_passwords() {
        let _guard = cwd_lock().lock().expect("lock cwd");
        let project_dir = unique_temp_project_dir();
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        std::fs::write(project_dir.join("start_daemon.py"), "").expect("write project marker");
        std::fs::write(
            project_dir.join(".env"),
            "AUTOFLUID_SERVER_MODE=server\nAUTOFLUID_SSH_PASSWORD=old\nAUTOFLUID_WS_A_PASSWORD=legacy-a\n",
        )
        .expect("write env");

        let previous_dir = std::env::current_dir().expect("current dir");
        std::env::set_current_dir(&project_dir).expect("set cwd");

        let mut config = SettingsConfig::default();
        config.remote_config.password = "legacy".to_string();
        config.workstations = vec![
            crate::settings::WorkstationConfig {
                id: "WS-A".to_string(),
                password: "secret-a".to_string(),
                ..Default::default()
            },
            crate::settings::WorkstationConfig {
                id: "WS-B".to_string(),
                password: String::new(),
                ..Default::default()
            },
            crate::settings::WorkstationConfig {
                id: "WS-C".to_string(),
                password: String::new(),
                ..Default::default()
            },
            crate::settings::WorkstationConfig {
                id: "WS-D".to_string(),
                password: "secret-d".to_string(),
                ..Default::default()
            },
        ];

        let result = write_env_passwords(&config);
        std::env::set_current_dir(previous_dir).expect("restore cwd");
        result.expect("write passwords");

        let contents = std::fs::read_to_string(project_dir.join(".env")).expect("read env");
        assert!(contents.contains("AUTOFLUID_SERVER_MODE=server\n"));
        assert!(contents.contains("AUTOFLUID_SSH_PASSWORD=legacy\n"));
        assert!(contents.contains("AUTOFLUID_WS_A_SSH_PASSWORD=secret-a\n"));
        assert!(contents.contains("AUTOFLUID_WS_B_SSH_PASSWORD=\n"));
        assert!(contents.contains("AUTOFLUID_WS_C_SSH_PASSWORD=\n"));
        assert!(contents.contains("AUTOFLUID_WS_D_SSH_PASSWORD=secret-d\n"));
        assert!(!contents.contains("AUTOFLUID_WS_A_PASSWORD=legacy-a\n"));

        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn write_env_passwords_ignores_commented_matching_keys() {
        let _guard = cwd_lock().lock().expect("lock cwd");
        let project_dir = unique_temp_project_dir();
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        std::fs::write(project_dir.join("start_daemon.py"), "").expect("write project marker");
        std::fs::write(
            project_dir.join(".env"),
            "#AUTOFLUID_WS_A_SSH_PASSWORD=old\n",
        )
        .expect("write env");

        let previous_dir = std::env::current_dir().expect("current dir");
        std::env::set_current_dir(&project_dir).expect("set cwd");

        let mut config = SettingsConfig::default();
        config.workstations = vec![crate::settings::WorkstationConfig {
            id: "WS-A".to_string(),
            password: "secret-a".to_string(),
            ..Default::default()
        }];

        let result = write_env_passwords(&config);
        std::env::set_current_dir(previous_dir).expect("restore cwd");
        result.expect("write passwords");

        let contents = std::fs::read_to_string(project_dir.join(".env")).expect("read env");
        assert!(contents.contains("#AUTOFLUID_WS_A_SSH_PASSWORD=old\n"));
        assert!(contents.contains("AUTOFLUID_WS_A_SSH_PASSWORD=secret-a\n"));

        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn apply_env_passwords_reads_blank_workstation_passwords() {
        let _guard = cwd_lock().lock().expect("lock cwd");
        let project_dir = unique_temp_project_dir();
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        std::fs::write(project_dir.join("start_daemon.py"), "").expect("write project marker");
        std::fs::write(
            project_dir.join(".env"),
            "AUTOFLUID_SSH_PASSWORD=legacy\nAUTOFLUID_WS_A_SSH_PASSWORD=secret-a\nAUTOFLUID_WS_B_SSH_PASSWORD=\n",
        )
        .expect("write env");

        let previous_dir = std::env::current_dir().expect("current dir");
        std::env::set_current_dir(&project_dir).expect("set cwd");

        let mut config = SettingsConfig::default();
        config.workstations = vec![
            crate::settings::WorkstationConfig {
                id: "WS-A".to_string(),
                password: "toml-a".to_string(),
                ..Default::default()
            },
            crate::settings::WorkstationConfig {
                id: "WS-B".to_string(),
                password: "toml-b".to_string(),
                auth_method: "password".to_string(),
                ..Default::default()
            },
        ];

        apply_env_passwords(&mut config);
        std::env::set_current_dir(previous_dir).expect("restore cwd");

        assert_eq!(config.remote_config.password, "legacy");
        assert_eq!(config.workstations[0].password, "secret-a");
        assert_eq!(config.workstations[1].password, "");
        assert_eq!(config.workstations[1].auth_method, "none");

        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn apply_env_passwords_ignores_legacy_workstation_password_key() {
        let _guard = cwd_lock().lock().expect("lock cwd");
        let project_dir = unique_temp_project_dir();
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        std::fs::write(project_dir.join("start_daemon.py"), "").expect("write project marker");
        std::fs::write(
            project_dir.join(".env"),
            "AUTOFLUID_WS_A_PASSWORD=secret-a\n",
        )
        .expect("write env");

        let previous_dir = std::env::current_dir().expect("current dir");
        std::env::set_current_dir(&project_dir).expect("set cwd");

        let mut config = SettingsConfig::default();
        config.workstations = vec![crate::settings::WorkstationConfig {
            id: "WS-A".to_string(),
            password: "toml-a".to_string(),
            ..Default::default()
        }];

        apply_env_passwords(&mut config);
        std::env::set_current_dir(previous_dir).expect("restore cwd");

        assert_eq!(config.workstations[0].password, "toml-a");

        let _ = std::fs::remove_dir_all(project_dir);
    }

    #[test]
    fn apply_env_passwords_preserves_key_auth_method() {
        let mut env_values = HashMap::new();
        env_values.insert(
            "AUTOFLUID_OCAR_SSH_PASSWORD".to_string(),
            "secret".to_string(),
        );
        let mut config = SettingsConfig::default();
        config.workstations = vec![crate::settings::WorkstationConfig {
            id: "ocar".to_string(),
            auth_method: "key".to_string(),
            key_filename: "/home/xkz/.ssh/ocar_media".to_string(),
            ..Default::default()
        }];

        apply_env_password_values(&mut config, &env_values);

        assert_eq!(config.workstations[0].auth_method, "key");
        assert_eq!(
            config.workstations[0].key_filename,
            "/home/xkz/.ssh/ocar_media"
        );
    }

    #[test]
    fn apply_env_passwords_uses_project_env_parser_semantics() {
        let _guard = cwd_lock().lock().expect("lock cwd");
        let project_dir = unique_temp_project_dir();
        std::fs::create_dir_all(&project_dir).expect("create project dir");
        std::fs::write(project_dir.join("start_daemon.py"), "").expect("write project marker");
        std::fs::write(
            project_dir.join(".env"),
            "export AUTOFLUID_WS_A_SSH_PASSWORD='secret-a'\nAUTOFLUID_WS_B_SSH_PASSWORD=\"secret-b\"\n",
        )
        .expect("write env");

        let previous_dir = std::env::current_dir().expect("current dir");
        std::env::set_current_dir(&project_dir).expect("set cwd");

        let mut config = SettingsConfig::default();
        config.workstations = vec![
            crate::settings::WorkstationConfig {
                id: "WS-A".to_string(),
                ..Default::default()
            },
            crate::settings::WorkstationConfig {
                id: "WS-B".to_string(),
                ..Default::default()
            },
        ];

        apply_env_passwords(&mut config);
        std::env::set_current_dir(previous_dir).expect("restore cwd");

        assert_eq!(config.workstations[0].password, "secret-a");
        assert_eq!(config.workstations[1].password, "secret-b");

        let _ = std::fs::remove_dir_all(project_dir);
    }
}
