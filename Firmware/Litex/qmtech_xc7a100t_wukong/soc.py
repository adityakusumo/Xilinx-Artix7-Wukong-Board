from migen import *
from migen.genlib.resetsync import AsyncResetSynchronizer

from litex.gen import *
from litei2c import LiteI2C
from litex.soc.cores.clock import *
from litex.soc.integration.soc_core import *
from litex.soc.integration.builder import *
from litex.soc.cores.video import VideoS7HDMIPHY, VideoTimingGenerator, video_timings
from litex.soc.cores.led import LedChaser
from litex.soc.cores.gpio import *

from litex.build.parser import LiteXArgumentParser
from litex_boards.platforms import qmtech_wukong

from litedram.modules import MT41K128M16
from litedram.phy import s7ddrphy

from liteeth.phy import LiteEthPHYGMII

# local modules
from modules.vtg2stream import VTG2Stream
from modules.stream2mm  import Stream2MM
from modules.mm2video   import MM2Video

kB = 1024
mB = 1024 * kB

sys_freq = 100e6

# Video parameters
VIDEO_TIMING  = "640x480@60Hz"
FB_DST_W      = 640
FB_DST_H      = 480
FB_SIZE       = FB_DST_W * FB_DST_H * 4   # bytes per frame (4 bytes/pixel)
FB_TOTAL_SIZE = FB_SIZE * 2                # 2 frames for double buffering (~2.4MB)
# Place framebuffer at top of DDR3, well away from BIOS/stack/heap.
# MT41K128M16 = 256MB → 0x40000000..0x4FFFFFFF
# Align down to 4KB boundary: 0x50000000 - 0x258000 = 0x4FDA8000
FB_BASE       = 0x50000000 - FB_TOTAL_SIZE


# CRG -----------------------------------------------------------------------------------------
class _CRG(LiteXModule):
    def __init__(self, platform, speed_grade, sys_clk_freq, pix_clk=25.175e6):
        self.rst          = Signal()
        self.cd_sys       = ClockDomain()
        self.cd_sys4x     = ClockDomain()
        self.cd_sys4x_dqs = ClockDomain()
        self.cd_idelay    = ClockDomain()
        self.cd_clk100    = ClockDomain()
        self.cd_hdmi      = ClockDomain()
        self.cd_hdmi5x    = ClockDomain()

        clk50 = platform.request("clk50")
        rst_n = platform.request("cpu_reset")

        # Main PLL (sys + DDR3 clocks)
        self.pll = pll = S7MMCM(speedgrade=speed_grade)
        self.comb += pll.reset.eq(~rst_n | self.rst)
        pll.register_clkin(clk50, 50e6)
        pll.create_clkout(self.cd_sys,       sys_clk_freq)
        pll.create_clkout(self.cd_sys4x,     4 * sys_clk_freq)
        pll.create_clkout(self.cd_sys4x_dqs, 4 * sys_clk_freq, phase=90)

        # IDelay PLL
        self.pll_idelay = pll_idelay = S7PLL(speedgrade=speed_grade)
        self.comb += pll_idelay.reset.eq(~rst_n | self.rst)
        pll_idelay.register_clkin(clk50, 50e6)
        pll_idelay.create_clkout(self.cd_idelay, 200e6)
        pll_idelay.create_clkout(self.cd_clk100, 100e6)
        self.idelayctrl = S7IDELAYCTRL(self.cd_idelay)

        # Video PLL (HDMI pixel + 5x serializer clocks)
        self.video_pll = video_pll = S7MMCM(speedgrade=speed_grade)
        self.comb += video_pll.reset.eq(~rst_n | self.rst)
        video_pll.register_clkin(clk50, 50e6)
        video_pll.create_clkout(self.cd_hdmi,   pix_clk)
        video_pll.create_clkout(self.cd_hdmi5x, 5 * pix_clk)


# BaseSoC -------------------------------------------------------------------------------------
class BaseSoC(SoCCore):
    def __init__(self,
        sys_clk_freq   = sys_freq,
        revision       = 3,
        speedgrade     = -2,
        with_ethernet  = False,
        with_etherbone = False,
        eth_ip         = "192.168.1.50",
        remote_ip      = None,
        eth_dynamic_ip = False,
        with_led_chaser= True,
        with_framebuffer = True,   # True: VTG→DDR3→HDMI, False: VTG→HDMI direct
        **kwargs):

        platform = qmtech_wukong.Platform(revision=revision, speedgrade=speedgrade)

        pix_clk = video_timings[VIDEO_TIMING]["pix_clk"]

        # CRG ----------------------------------------------------------------------------------
        self.crg = _CRG(platform, speedgrade, sys_clk_freq, pix_clk=pix_clk)

        # SoCCore ------------------------------------------------------------------------------
        SoCCore.__init__(self, platform, sys_clk_freq,
            ident = f"LiteX SoC on QMTECH Wukong Board V{revision} - VTG→DDR3→HDMI",
            **kwargs
        )

        # DDR3 SDRAM ---------------------------------------------------------------------------
        if not self.integrated_main_ram_size:
            self.ddrphy = s7ddrphy.A7DDRPHY(
                platform.request("ddram"),
                memtype      = "DDR3",
                nphases      = 4,
                sys_clk_freq = sys_clk_freq,
            )
            self.add_sdram("sdram",
                phy           = self.ddrphy,
                module        = MT41K128M16(sys_clk_freq, "1:4"),
                l2_cache_size = kwargs.get("l2_size", 8192),
            )

        # Framebuffer lives inside DDR3 main_ram.
        # FB_BASE is passed directly to DMA modules — no bus region needed
        # because LiteDRAMDMAWriter/Reader bypass the SoC bus entirely.

        # ============================================================
        # VTG → Stream2MM → DDR3 → MM2Video → HDMI pipeline
        # ============================================================

        # HDMI PHY
        self.videophy = VideoS7HDMIPHY(
            platform.request("hdmi_out"),
            clock_domain = "hdmi",
        )

        # ---- Writer side: VTG → VTG2Stream (always present) ----
        vtg_write = VideoTimingGenerator(
            default_video_timings = video_timings[VIDEO_TIMING]
        )
        vtg_write = ClockDomainsRenamer("hdmi")(vtg_write)
        self.add_module("vtg_write", vtg_write)

        vtg2stream = VTG2Stream(
            clock_domain = "hdmi",
            h_active     = FB_DST_W,
            v_active     = FB_DST_H,
        )
        self.add_module("vtg2stream", vtg2stream)
        self.comb += vtg_write.source.connect(vtg2stream.sink)

        if with_framebuffer:
            # ---- Path A: VTG2Stream → DDR3 → MM2Video → HDMI ----
            dma_wr_port = self.sdram.crossbar.get_port()
            stream2mm = Stream2MM(
                dram_port = dma_wr_port,
                fb_base   = FB_BASE,
                dst_w     = FB_DST_W,
                dst_h     = FB_DST_H,
            )
            self.add_module("stream2mm", stream2mm)
            self.comb += vtg2stream.source.connect(stream2mm.sink)

            vtg_read = VideoTimingGenerator(
                default_video_timings = video_timings[VIDEO_TIMING]
            )
            vtg_read = ClockDomainsRenamer("hdmi")(vtg_read)
            self.add_module("vtg_read", vtg_read)

            dma_rd_port = self.sdram.crossbar.get_port()
            mm2video = MM2Video(
                fb_base      = FB_BASE,
                fifo_depth   = 16 * kB,
                dram_port    = dma_rd_port,
                video_out_cd = "hdmi",
                dst_w        = FB_DST_W,
                dst_h        = FB_DST_H,
            )
            self.add_module("mm2video", mm2video)

            self.comb += [
                vtg_read.source.connect(mm2video.vtg_sink),
                mm2video.source.connect(self.videophy.sink),
            ]

            # CDC for buffer_write_sel: hdmi → sys
            from migen.genlib.cdc import MultiReg
            buffer_write_sel_cdc = Signal()
            self.specials += MultiReg(
                stream2mm.buffer_write_sel,
                buffer_write_sel_cdc,
                "sys"
            )
            self.comb += mm2video.buffer_read_sel.eq(~buffer_write_sel_cdc)

        else:
            # ---- Path B: VTG2Stream → HDMI directly (no DDR3) ----
            # Adapt video_stream_layout → video_data_layout for HDMI PHY
            # vtg2stream exposes r/g/b/de/hsync/vsync directly
            from litex.soc.cores.video import video_data_layout
            self.comb += [
                self.videophy.sink.valid.eq(vtg_write.source.valid),
                self.videophy.sink.de.eq(vtg2stream.de),
                self.videophy.sink.hsync.eq(vtg2stream.hsync),
                self.videophy.sink.vsync.eq(vtg2stream.vsync),
                self.videophy.sink.r.eq(vtg2stream.r),
                self.videophy.sink.g.eq(vtg2stream.g),
                self.videophy.sink.b.eq(vtg2stream.b),
                vtg_write.source.ready.eq(self.videophy.sink.ready),
            ]

        # Ethernet / Etherbone -----------------------------------------------------------------
        if with_ethernet or with_etherbone:
            self.ethphy = LiteEthPHYGMII(
                clock_pads = self.platform.request("eth_clocks"),
                pads       = self.platform.request("eth"),
            )
            if with_etherbone:
                self.add_etherbone(phy=self.ethphy, ip_address=eth_ip, with_ethmac=with_ethernet)
            if with_ethernet:
                self.add_ethernet(phy=self.ethphy, nrxslots=2,
                    dynamic_ip=eth_dynamic_ip, local_ip=eth_ip, remote_ip=remote_ip)

        # LEDs ---------------------------------------------------------------------------------
        if with_led_chaser:
            self.leds = LedChaser(
                pads         = platform.request_all("user_led"),
                sys_clk_freq = sys_clk_freq,
            )


# Build ---------------------------------------------------------------------------------------
def main():
    parser = LiteXArgumentParser(
        platform    = qmtech_wukong.Platform,
        description = "LiteX SoC - VTG→DDR3→HDMI on QMTECH Wukong Artix-7.",
    )
    parser.add_target_argument("--sys-clk-freq", default=sys_freq, type=float,
        help="System clock frequency.")
    parser.add_target_argument("--revision",     default=3,
        help="Board version (1, 2 or 3).")
    parser.add_target_argument("--speedgrade",   default=-2, type=int,
        help="FPGA speedgrade (-1 or -2).")

    ethopts = parser.target_group.add_mutually_exclusive_group()
    ethopts.add_argument("--with-ethernet",  action="store_true", help="Enable Ethernet.")
    ethopts.add_argument("--with-etherbone", action="store_true", help="Enable Etherbone.")
    parser.add_target_argument("--eth-ip",         default="192.168.1.50")
    parser.add_target_argument("--eth-dynamic-ip", action="store_true")
    parser.add_target_argument("--remote-ip",      default="192.168.1.100")
    parser.add_target_argument("--with-framebuffer", action="store_true", default=False,
        help="Route color bars through DDR3 framebuffer (default: direct to HDMI).")

    args = parser.parse_args()

    soc = BaseSoC(
        sys_clk_freq     = args.sys_clk_freq,
        revision         = int(args.revision),
        speedgrade       = args.speedgrade,
        with_ethernet    = args.with_ethernet,
        with_etherbone   = args.with_etherbone,
        eth_ip           = args.eth_ip,
        eth_dynamic_ip   = args.eth_dynamic_ip,
        remote_ip        = args.remote_ip,
        with_framebuffer = args.with_framebuffer,
        **parser.soc_argdict,
    )

    builder = Builder(soc, **parser.builder_argdict)
    if args.build:
        builder.build(**parser.toolchain_argdict)

    if args.load:
        prog = soc.platform.create_programmer()
        prog.load_bitstream(builder.get_bitstream_filename(mode="sram"))


if __name__ == "__main__":
    main()
