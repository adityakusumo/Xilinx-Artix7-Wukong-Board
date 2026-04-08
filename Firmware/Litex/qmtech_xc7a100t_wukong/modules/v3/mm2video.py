from migen import *
from litex.gen import *
from litex.soc.interconnect import stream
from litex.soc.interconnect.csr import *
from litedram.frontend.dma import LiteDRAMDMAReader
from litex.soc.cores.video import video_timing_layout, video_data_layout
from migen.genlib.cdc import MultiReg

# ============================================================
# MM2Video
# Reads framebuffer from DDR3 and outputs pixel stream
# synchronized to VideoTimingGenerator.
#
# Adapted from hudmon mm2video.py for Artix-7 DDR3.
#
# vtg_sink : video_timing_layout (from VideoTimingGenerator)
# source   : video_data_layout  (to HDMI PHY)
# ============================================================
class MM2Video(LiteXModule):
    def __init__(self, fb_base, fifo_depth, dram_port, video_out_cd, dst_w=640, dst_h=480):
        self.vtg_sink  = vtg_sink = stream.Endpoint(video_timing_layout)
        self.source    = source   = stream.Endpoint(video_data_layout)
        self.underflow = Signal()

        # ------------------------------------------------------------------
        # Double buffer read selector
        # Comes from top-level (= ~buffer_write_sel of Stream2MM)
        # Synchronized sys → sys (already in sys domain from top)
        # ------------------------------------------------------------------
        self.buffer_read_sel = Signal(reset=0)
        buffer_read_sel_sys  = Signal(reset=0)
        buffer_read_sel_sync = Signal()

        self.specials += MultiReg(self.buffer_read_sel, buffer_read_sel_sync, "sys")

        # ------------------------------------------------------------------
        # Address calculation
        # ------------------------------------------------------------------
        depth            = 32                               # bits per pixel
        shift            = log2_int(dram_port.data_width // 8)
        frame_words      = (dst_w * dst_h * (depth // 8)) >> shift
        base             = Signal(dram_port.address_width, reset=(fb_base >> shift))
        base_offset      = Signal(dram_port.address_width)

        self.comb += base_offset.eq(base + buffer_read_sel_sys * frame_words)

        # ------------------------------------------------------------------
        # DMA Reader
        # ------------------------------------------------------------------
        self.dma_reader = LiteDRAMDMAReader(
            port          = dram_port,
            fifo_buffered = True,
            fifo_depth    = fifo_depth // (dram_port.data_width // 8),
        )

        # ------------------------------------------------------------------
        # Converter: DRAM bus width → 32-bit pixel
        # ------------------------------------------------------------------
        self.conv = stream.Converter(
            nbits_from = dram_port.data_width,
            nbits_to   = depth,
        )
        self.comb += self.dma_reader.source.connect(self.conv.sink)

        # ------------------------------------------------------------------
        # Clock domain crossing: sys → pixel clock
        # ------------------------------------------------------------------
        self.cdc_data = stream.ClockDomainCrossing(
            layout  = [("data", depth)],
            cd_from = "sys",
            cd_to   = video_out_cd,
        )
        self.comb += self.conv.source.connect(self.cdc_data.sink)

        # ------------------------------------------------------------------
        # FSM A: Address Generator (sys domain)
        # Sequentially reads entire frame from DDR3
        # ------------------------------------------------------------------
        offset = Signal(dram_port.address_width)

        fsm_addr = FSM(reset_state="IDLE")
        fsm_addr = ResetInserter()(fsm_addr)
        self.submodules += fsm_addr

        fsm_addr.act("IDLE",
            NextValue(offset, 0),
            NextState("RUN"),
        )
        fsm_addr.act("RUN",
            self.dma_reader.sink.valid.eq(1),
            self.dma_reader.sink.last.eq(offset == (frame_words - 1)),
            self.dma_reader.sink.address.eq(base_offset + offset),
            If(self.dma_reader.sink.ready,
                NextValue(offset, offset + 1),
                If(self.dma_reader.sink.last,
                    NextValue(offset, 0),
                    # update active buffer after frame DMA completes
                    NextValue(buffer_read_sel_sys, buffer_read_sel_sync),
                )
            )
        )

        # ------------------------------------------------------------------
        # FSM B: Data Streamer (pixel clock domain)
        # Gates pixels behind VTG timing (only during de)
        # ------------------------------------------------------------------
        video_pipe_source = self.cdc_data.source
        first = Signal()

        fsm_data = FSM(reset_state="SYNC")
        fsm_data = ClockDomainsRenamer(video_out_cd)(fsm_data)
        fsm_data = ResetInserter()(fsm_data)
        self.submodules += fsm_data
        self.specials   += MultiReg(fsm_addr.reset, fsm_data.reset, video_out_cd)

        fsm_data.act("SYNC",
            vtg_sink.ready.eq(1),
            If(fsm_data.reset,
                vtg_sink.ready.eq(0),
                NextValue(first, 1),
            ),
            If(vtg_sink.valid & vtg_sink.last,
                NextState("RUN"),
            ),
            vtg_sink.connect(source, keep={"hsync", "vsync"}),
        )

        fsm_data.act("RUN",
            vtg_sink.ready.eq(1),
            If(vtg_sink.valid & vtg_sink.de,
                video_pipe_source.connect(source, keep={"valid", "ready"}),
                If(first,
                    source.valid.eq(0),
                ),
                vtg_sink.ready.eq(source.valid & source.ready),
                If(video_pipe_source.valid & video_pipe_source.last,
                    NextValue(first, 0),
                    NextState("SYNC"),
                ),
            ),
            vtg_sink.connect(source, keep={"de", "hsync", "vsync"}),
        )

        # ------------------------------------------------------------------
        # Output pixel data: unpack 32-bit → R,G,B
        # Pixel format matches Stream2MM: Cat(R, G, B, 0xFF)
        # ------------------------------------------------------------------
        self.comb += [
            source.r.eq(video_pipe_source.data[0:8]),
            source.g.eq(video_pipe_source.data[8:16]),
            source.b.eq(video_pipe_source.data[16:24]),
        ]

        # ------------------------------------------------------------------
        # Underflow indicator
        # ------------------------------------------------------------------
        self.comb += self.underflow.eq(~source.valid)
