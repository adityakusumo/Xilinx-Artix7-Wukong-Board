from migen import *
from litex.gen import LiteXModule
from litex.soc.interconnect import stream
from litex.soc.interconnect.csr import *

# Stream layout: x, y, data (RGB888 packed as 32-bit), valid, ready
video_stream_layout = [
    ("x",    12),
    ("y",    12),
    ("data", 32),
]

# ============================================================
# VTG2Stream
# Converts VideoTimingGenerator timing output into a pixel
# stream with x/y coordinates and color bar pattern.
#
# sink  : video_timing_layout (from VideoTimingGenerator)
# source: video_stream_layout (to Stream2MM)
#
# Clock domain: video_out_cd (pixel clock)
# ============================================================
class VTG2Stream(LiteXModule):
    def __init__(self, clock_domain, h_active=640, v_active=480):
        from litex.soc.cores.video import video_timing_layout

        self.sink   = stream.Endpoint(video_timing_layout)   # from VTG
        self.source = stream.Endpoint(video_stream_layout)   # to Stream2MM

        # --------------------------------------------------------
        # Pixel coordinate counters (in pixel clock domain)
        # --------------------------------------------------------
        x = Signal(12)
        y = Signal(12)

        cd_sync = getattr(self.sync, clock_domain)

        cd_sync += [
            If(self.sink.valid & self.sink.ready,
                If(self.sink.de,
                    If(x == (h_active - 1),
                        x.eq(0),
                    ).Else(
                        x.eq(x + 1),
                    )
                ).Elif(self.sink.hsync,   # falling into blanking → reset x
                    x.eq(0),
                ),
                If(self.sink.vsync,
                    y.eq(0),
                ).Elif(self.sink.de & (x == (h_active - 1)),
                    If(y == (v_active - 1),
                        y.eq(0),
                    ).Else(
                        y.eq(y + 1),
                    )
                )
            )
        ]

        r = Signal(8)
        g = Signal(8)
        b = Signal(8)

        self.comb += [
            If(x < 80,
                r.eq(0xFF), g.eq(0xFF), b.eq(0xFF),
            ).Elif(x < 160,
                r.eq(0xFF), g.eq(0xFF), b.eq(0x00),
            ).Elif(x < 240,
                r.eq(0x00), g.eq(0xFF), b.eq(0xFF),
            ).Elif(x < 320,
                r.eq(0x00), g.eq(0xFF), b.eq(0x00),
            ).Elif(x < 400,
                r.eq(0xFF), g.eq(0x00), b.eq(0xFF),
            ).Elif(x < 480,
                r.eq(0xFF), g.eq(0x00), b.eq(0x00),
            ).Elif(x < 560,
                r.eq(0x00), g.eq(0x00), b.eq(0xFF),
            ).Else(
                r.eq(0x00), g.eq(0x00), b.eq(0x00),
            )
        ]

        # expose r/g/b for direct HDMI bypass path in soc.py
        self.r = r
        self.g = g
        self.b = b
        self.de     = self.sink.de
        self.hsync  = self.sink.hsync
        self.vsync  = self.sink.vsync

        # --------------------------------------------------------
        # Output: only valid during active pixels (de)
        # --------------------------------------------------------
        self.comb += [
            self.source.valid.eq(self.sink.valid & self.sink.de),
            self.source.x.eq(x),
            self.source.y.eq(y),
            self.source.data.eq(Cat(r, g, b, 0xFF)),  # RGBA, A=0xFF unused

            # VTG sink: consume timing every cycle
            self.sink.ready.eq(1),
        ]
