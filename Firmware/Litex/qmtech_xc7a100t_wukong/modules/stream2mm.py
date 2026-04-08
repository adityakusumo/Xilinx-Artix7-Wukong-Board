from migen import *
from litex.gen import *
from litex.soc.interconnect.csr import *
from litex.soc.interconnect import stream
from litedram.frontend.dma import LiteDRAMDMAWriter

from .vtg2stream import video_stream_layout

# ============================================================
# Stream2MM
# Takes pixel stream (RGB888, 32-bit per pixel) and writes
# it into DDR3 via LiteDRAMDMAWriter.
#
# Adapted from hudmon stream2mm.py for Artix-7 DDR3.
# Differences from hudmon:
#   - DDR3 uses wider bus (256-bit typical), so Converter
#     ratio changes accordingly.
#   - Double buffering retained (buffer_write_sel output).
#
# sink          : video_stream_layout (from VTG2Stream)
# buffer_write_sel : Signal indicating which buffer is being written
# ============================================================
class Stream2MM(LiteXModule):
    def __init__(self, dram_port, fb_base=0x40000000, dst_w=640, dst_h=480):
        self.sink = stream.Endpoint(video_stream_layout)

        # ------------------------------------------------------------------
        # Stream Converter: 32-bit pixel → DRAM bus width
        # e.g. 256-bit bus → 8 pixels per DRAM word
        # ------------------------------------------------------------------
        self.conv = stream.Converter(
            nbits_from = 32,
            nbits_to   = dram_port.data_width,
        )

        # ------------------------------------------------------------------
        # Address calculation
        # ------------------------------------------------------------------
        dram_width_byte  = dram_port.data_width // 8
        frame_size_byte  = dst_w * dst_h * 4           # 4 bytes per pixel (RGB888 + pad)
        frame_size_words = frame_size_byte // dram_width_byte

        frame_sel  = Signal(reset=0)
        frame_base = Signal(dram_port.address_width)

        # base word address (byte address >> log2(bus_bytes))
        shift = log2_int(dram_width_byte)
        self.comb += frame_base.eq(
            (fb_base >> shift) + frame_sel * frame_size_words
        )

        # ------------------------------------------------------------------
        # Pixel coordinate tracking (for EOF detection)
        # ------------------------------------------------------------------
        src_x = Signal(12)
        src_y = Signal(12)

        self.sync += [
            If(self.sink.valid & self.sink.ready,
                src_x.eq(self.sink.x),
                src_y.eq(self.sink.y),
            )
        ]

        # pixel index within the frame (word address offset)
        pixel_index = Signal(32)
        self.comb += pixel_index.eq(src_y * dst_w + src_x)

        # ------------------------------------------------------------------
        # EOF detection and buffer swap
        # ------------------------------------------------------------------
        eof   = Signal()
        eof_d = Signal()

        self.comb += eof.eq(
            (src_x == (dst_w - 1)) & (src_y == (dst_h - 1))
        )

        self.sync += [
            eof_d.eq(eof),
            If(eof & ~eof_d,
                frame_sel.eq(~frame_sel),
            )
        ]

        # ------------------------------------------------------------------
        # Connect sink → converter
        # ------------------------------------------------------------------
        self.comb += self.sink.connect(self.conv.sink, omit={"x", "y"})

        # ------------------------------------------------------------------
        # DMA Writer
        # ------------------------------------------------------------------
        self.dma_writer = LiteDRAMDMAWriter(
            port          = dram_port,
            with_csr      = False,
            fifo_buffered = True,
            fifo_depth    = 1 * KILOBYTE,
        )

        # address: base word + pixel_index scaled to DRAM word size
        # each DRAM word holds (dram_port.data_width // 32) pixels
        pixels_per_word = dram_port.data_width // 32
        self.comb += self.dma_writer.sink.address.eq(
            frame_base + (pixel_index >> log2_int(pixels_per_word))
        )

        self.comb += [
            self.dma_writer.sink.data.eq(self.conv.source.data),
            self.dma_writer.sink.valid.eq(self.conv.source.valid),
            self.conv.source.ready.eq(self.dma_writer.sink.ready),
        ]

        # ------------------------------------------------------------------
        # Expose write buffer selector for double-buffering coordination
        # ------------------------------------------------------------------
        self.buffer_write_sel = Signal()
        self.comb += self.buffer_write_sel.eq(frame_sel)
