# Config

One YAML file says where the data comes from and which model to use. Changing the data source means changing the file, not the code.

```yaml
data_source:
  adapter: csv                      # csv | jsonl | rss | plugin
  path: examples/posts_sample.csv   # relative to the config file
  # url: [https://example.com/rss]  # rss only: live feeds (path = saved feed files)
  # columns: {created_at: date}     # file column -> schema field
  # defaults: {platform: news}      # values for fields the file lacks
  # assume_tz: Asia/Jakarta         # for dates without a time zone
model:
  endpoint: http://localhost:8000/v1
  name: Qwen3.6-27B
  api_key_env: LLM_API_KEY          # optional: the NAME of an environment variable
language: id
timezone: Asia/Jakarta
```

```python
from slmcp.config import load_config, build_adapter

config = load_config("config.yaml")
adapter = build_adapter(config)
key = config.model.api_key()          # read from the environment, or None
```

## Installed adapter plugins

Install the plugin package in the same Python environment as Social Listening MCP. Set `data_source.adapter`
to `plugin` and use `module` to name its importable class. The class must be a concrete subclass of
[`Adapter`](adapters.md) and is constructed with the named arguments under `options`.

This example uses the installed file adapter with the repository's synthetic data. Run it from the
repository root. For a separate package, replace `module` and `options` with the values it documents.

```yaml
data_source:
  adapter: plugin
  module: slmcp.adapters.csv_json:FileAdapter
  options:
    path: examples/posts_sample.csv
model:
  endpoint: http://localhost:8000/v1
  name: local-model
today: 2026-11-10
```

Plugin options are passed unchanged. The plugin interprets any paths and reads its own environment variables.
If it accepts a credential reference such as `api_key_env`, put the environment variable's name in that field.
Keep plugin configuration under operator control. Building a plugin adapter imports and runs installed Python code.

## Analysis period limit

Set `max_analysis_days: 31` at the top level to cap the requested date range for the five social
listening MCP tools. Dates are inclusive and use WIB. When a request is longer than the limit,
the tools keep the latest days within that request, ending on the requested end date. The response
includes a warning and a `period_limit` field with the requested and applied dates.

The spike lookback and an entity trend's previous period are calculated from the applied dates
using the usual rules. Omit `max_analysis_days` for the existing behavior. Report jobs use their
own date rules.

## Rules
- **No keys or tokens in the file.** A field whose name contains key, token, password or secret and has a value is refused. Put the value in the environment and supply its name in an `*_env` field supported by the model or adapter.
- **Free, open models only** in examples (e.g. Qwen or Llama served by llama.cpp or Ollama).
- The file is parsed as data with `yaml.safe_load`. A plugin is imported when the adapter is built.
- Configuration errors raise `ConfigError` with the affected field. Plugin initialization errors omit the plugin's exception text, which can contain connection details.

## Why PyYAML
The standard library has no YAML reader, and the plan asks for YAML (comments, easy to edit by hand). PyYAML is small, widely used, and `safe_load` only builds plain data. It is the project's first runtime dependency. (TOML would need no dependency, via `tomllib`, but it's less familiar for this kind of file.)
