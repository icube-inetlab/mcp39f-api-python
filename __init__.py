"""Driver for the Microchip MCP39F511N mains power monitor.

Entry points: the ``mcp39f`` command (``cli``), ``pipeline.Pipeline`` (readings
in, output lines out), ``device.polling.Poller`` (the port polled into
readings), ``config.load_config`` and ``transport.SerialPort``.
"""

__version__ = "0.1.0"
