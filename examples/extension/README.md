# AppDaemon Extension Example

This directory is an independently buildable Python package. It is not installed as an
AppDaemon dependency and is not included in the AppDaemon wheel.

## Build and install

```bash
cd examples/extension
python -m build
python -m pip install dist/appdaemon_extension_example-0.1.0-py3-none-any.whl
```

Enable it in `appdaemon.yaml`:

```yaml
extensions:
  example:
    enabled: true
```

Open `/example` and use the JSON endpoint at `/example/api/status`.

## Development

```bash
python -m pip install -e examples/extension
```

Remove the package with:

```bash
python -m pip uninstall appdaemon-extension-example
```
