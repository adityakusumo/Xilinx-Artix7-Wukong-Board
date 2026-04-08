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

        # --------------------------------------------------------
        # Color bar generator (8 bars)
        # bar width = h_active / 8 = 80 pixels for 640
        # Colors: white, yellow, cyan, green, magenta, red, blue, black
        # --------------------------------------------------------
        bar_w = h_active // 8   # 80 for 640-wide

        r = Signal(8)
        g = Signal(8)
        b = Signal(8)

        self.comb += [
            Case(x[3:7] if bar_w == 80 else x >> log2_int(bar_w), {   # bar index
                0: [r.eq(0xFF), g.eq(0xFF), b.eq(0xFF)],  # white
                1: [r.eq(0xFF), g.eq(0xFF), b.eq(0x00)],  # yellow
                2: [r.eq(0x00), g.eq(0xFF), b.eq(0xFF)],  # cyan
                3: [r.eq(0x00), g.eq(0xFF), b.eq(0x00)],  # green
                4: [r.eq(0xFF), g.eq(0x00), b.eq(0xFF)],  # magenta
                5: [r.eq(0xFF), g.eq(0x00), b.eq(0x00)],  # red
                6: [r.eq(0x00), g.eq(0x00), b.eq(0xFF)],  # blue
                7: [r.eq(0x00), g.eq(0x00), b.eq(0x00)],  # black
            })
        ]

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
