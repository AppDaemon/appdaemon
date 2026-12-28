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
The manifest also contributes an Example navigation link, discoverable through
the stream by authenticated users with `state.read`. The link's visibility does
not restrict access to the public example page or its endpoints.

The versioned configuration contribution adds General and Advanced pages with
different visibility capabilities. General stores a greeting in the extension's
private storage: reading requires `state.read` and saving requires `state.write`.
It works independently at `/example/configuration.html` and, when hosted in
Admin, uses the scoped JSON message-port bridge. The static pages contain no
privileged data; the configuration API enforces authorization separately. This
example requires a core release supporting configuration contributions.

## Development

```bash
python -m pip install -e examples/extension
```

Remove the package with:

```bash
python -m pip uninstall appdaemon-extension-example
```
