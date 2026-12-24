"""Shared pytest configuration for the AutoFluid test suite.

Each test creates isolated temp directories via pytest's `tmp_path` fixture;
the new control plane (`autofluid/`) has no module-level mutable singletons.
"""
