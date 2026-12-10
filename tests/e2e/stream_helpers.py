"""Observe real browser EventSource lifecycles without replacing networking."""


def observe_streams(page):
    """Keep native networking while exposing stream lifecycle to assertions."""
    page.add_init_script("""(() => {
      window.statusStreams = [];
      const NativeEventSource = window.EventSource;
      window.EventSource = class extends NativeEventSource {
        constructor(...args) {
          super(...args);
          window.statusStreams.push(this);
        }
      };
    })();""")


def assert_streams_closed(page):
    page.wait_for_function(
        "window.statusStreams.length > 0 && "
        "window.statusStreams.every(stream => stream.readyState === 2)"
    )
