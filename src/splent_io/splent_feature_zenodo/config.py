"""
zenodo feature configuration.

[tool.splent.config_schema] in pyproject.toml declares every ZENODO_* key,
its type and range, and the framework resolves each one into app.config,
typed, right after inject_config: the default, the product's
[tool.splent.config], then the environment. A timeout that is not a number
of seconds, or an access right Zenodo does not take from here, stops the
start, naming the key. ZenodoService reads them from app.config.
"""


def inject_config(app):
    """Nothing to derive: the framework resolves every declared key."""
