"""PH Agent Hub browser worker (Issue #783).

A standalone service that owns the stateful Chromium contexts behind the
hub's interactive browser tool.  It is deliberately a separate container:
Chromium memory growth, crashes and (above all) the browser's network
position must not live inside the API process.
"""

__version__ = "1.0.0"
