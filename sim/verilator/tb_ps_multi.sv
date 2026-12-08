`timescale 1ns/1fs
// PS bridge protocol regression: independent AW/W/R stalls, delayed B responses,
// masked chunk stores, byte stores, tagged reads, and host cache invalidation.
module tb_ps_multi #(parameter int HP_PORTS = 2, D = 64, READ_DEPTH = 16, READ_CHUNKS = 8,
                    AXI_DATA_WIDTH = 256, VENDOR_PATH = 0, A_CACHE_LINES = 8, WRITE_DEPTH = 4,
                    STRIPE_WEIGHTS = 1, ADAPTIVE_WEIGHTS = 0);
  localparam int CW = D/4;
  localparam int STREAM_N = (READ_DEPTH*READ_CHUNKS+8 > 24) ? READ_DEPTH*READ_CHUNKS+8 : 24;
  logic clk = 0, mem_clk = 0;
  // The vendor path uses the deployment clocks; the direct model uses 100 MHz.
  always #(500.0/332.8125) mem_clk = !mem_clk;
  always #(VENDOR_PATH ? 500.0/177.5 : 5.0) clk = !clk;
  logic rst = 1, a_flush = 0;
  logic [9:0] cache_events;
  logic a_req = 0, a_we = 0, sw_req = 0, b_req = 0, b_we = 0, b_tag = 0;
  logic [31:0] a_addr = 0, a_wdata = 0, sw_addr = 0, sw_wdata = 0, b_addr = 0;
  logic [3:0] a_be = 0, sw_be = 0;
  logic [CW-1:0] b_wmask = 0;
  logic [D*8-1:0] b_wdata = 0, b_rdata;
  logic [255:0] a_rdata;
  logic a_rdy, a_rvalid, sw_rdy, b_rdy, b_rvalid, b_rtag, wr_idle, rd_idle, error;
  logic [HP_PORTS-1:0][39:0] m_axi_awaddr, m_axi_araddr;
  logic [HP_PORTS-1:0][7:0] m_axi_awlen, m_axi_arlen;
  logic [HP_PORTS-1:0][2:0] m_axi_awsize, m_axi_arsize;
  logic [HP_PORTS-1:0][1:0] m_axi_awburst, m_axi_arburst;
  logic [HP_PORTS-1:0][5:0] m_axi_awid, m_axi_arid, m_axi_bid, m_axi_rid;
  logic [HP_PORTS-1:0] m_axi_awlock, m_axi_arlock;
  logic [HP_PORTS-1:0][3:0] m_axi_awcache, m_axi_arcache, m_axi_awqos, m_axi_arqos;
  logic [HP_PORTS-1:0][2:0] m_axi_awprot, m_axi_arprot;
  logic [HP_PORTS-1:0] m_axi_awvalid, m_axi_arvalid, m_axi_awready, m_axi_arready;
  logic [HP_PORTS-1:0][AXI_DATA_WIDTH-1:0] m_axi_wdata, m_axi_rdata;
  logic [HP_PORTS-1:0][AXI_DATA_WIDTH/8-1:0] m_axi_wstrb;
  logic [HP_PORTS-1:0] m_axi_wlast, m_axi_wvalid, m_axi_wready;
  logic [HP_PORTS-1:0][1:0] m_axi_bresp, m_axi_rresp;
  logic [HP_PORTS-1:0] m_axi_bvalid, m_axi_rvalid, m_axi_rlast;
  logic [HP_PORTS-1:0] m_axi_bready, m_axi_rready;
  otpu_ps_dram_multi #(.HP_PORTS(HP_PORTS), .BASE(0), .D(D), .READ_DEPTH(READ_DEPTH), .READ_CHUNKS(READ_CHUNKS),
    .STRIPE_WEIGHTS(STRIPE_WEIGHTS),
    .ADAPTIVE_WEIGHTS(ADAPTIVE_WEIGHTS),
    .B_DEPTH(READ_DEPTH > 8 ? READ_DEPTH : 8), .AXI_DATA_WIDTH(AXI_DATA_WIDTH),
    .A_CACHE_LINES(A_CACHE_LINES), .WRITE_DEPTH(WRITE_DEPTH)) dut (.*);

  logic hold_bulk = 0, hold_reads = 0, hold_b = 0, inject_b_error = 0, inject_r_error = 0;
  int read_bursts, max_read_pending, cycles;
  otpu_ps_multi_mem #(.HP_PORTS(HP_PORTS), .DATA_WIDTH(AXI_DATA_WIDTH), .READ_DEPTH(READ_DEPTH),
    .WRITE_DEPTH(WRITE_DEPTH)) memory_model (.*);
  logic [31:0] expected [2048];
  logic [D*8-1:0] want_b [4096];
  logic [255:0] want_a [512];
  bit want_tag [4096];
  wire [31:0] hp1_buffered;
  wire chosen_b_path;
  localparam int ROUTE_BIT = $clog2(CW)+$clog2(READ_CHUNKS);
  bit last_weight_path = 0, seen_group = 0, seen_path;
  logic [31:ROUTE_BIT] seen_key;
  always @(posedge clk) begin
    if(rst) seen_group <= 0;
    else if(b_req && b_rdy) begin
      if(b_we) seen_group <= 0;
      else if(!b_tag) begin
        last_weight_path <= chosen_b_path;
        if(ADAPTIVE_WEIGHTS && seen_group && seen_key==b_addr[31:ROUTE_BIT] && chosen_b_path!=seen_path)
          $fatal(1,"adaptive router split a weight burst across ports");
        seen_group<=1;seen_key<=b_addr[31:ROUTE_BIT];seen_path<=chosen_b_path;
      end
    end
  end
  if (STRIPE_WEIGHTS && HP_PORTS == 2) begin
    assign hp1_buffered = 32'(dut.g_stripe.available[1]);
    assign chosen_b_path = dut.g_stripe.selected;
  end else begin
    assign hp1_buffered = 0;
    assign chosen_b_path = 0;
  end
  int sent_a = 0, sent_b = 0, got_a = 0, got_b = 0;
  // Capture expected data at request acceptance: a later queued write may
  // change memory before an older read returns. Tags and responses stay ordered.
  always @(negedge clk) if (!rst) begin
    if (a_rvalid) begin
      if (got_a >= sent_a || a_rdata !== want_a[got_a]) $fatal(1, "A response %0d differs: actual %h expected %h", got_a, a_rdata, want_a[got_a]);
      got_a++;
    end
    if (b_rvalid) begin
      if (got_b >= sent_b || b_rdata !== want_b[got_b] || b_rtag !== want_tag[got_b])
        $fatal(1, "B response %0d differs (tag %0d)", got_b, b_rtag);
      got_b++;
    end
  end
  task automatic send_a(input int at);
    @(negedge clk); a_req = 1; a_we = 0; a_addr = at;
    do @(posedge clk); while (!a_rdy);
    for (int w = 0; w < 8; w++) want_a[sent_a][32*w +: 32] = expected[(at & ~7)+w];
    sent_a++;
    @(negedge clk); a_req = 0;
  endtask
  task automatic send_b(input int at, input bit tag);
    @(negedge clk); b_req = 1; b_we = 0; b_addr = at; b_tag = tag;
    do @(posedge clk); while (!b_rdy);
    for (int w = 0; w < CW; w++) want_b[sent_b][32*w +: 32] = expected[at+w];
    want_tag[sent_b] = tag; sent_b++;
    @(negedge clk); b_req = 0;
  endtask
  task automatic send_sw(input int at, input logic [31:0] value, input logic [3:0] enables);
    @(negedge clk); sw_req = 1; sw_addr = at; sw_wdata = value; sw_be = enables;
    do @(posedge clk); while (!sw_rdy);
    for (int b = 0; b < 4; b++) if (enables[b]) expected[at][8*b +: 8] = value[8*b +: 8];
    @(negedge clk); sw_req = 0;
  endtask
  task automatic send_write_b(input int at, input logic [CW-1:0] enables,
                              input logic [31:0] prefix = 32'hba100000);
    @(negedge clk); b_req = 1; b_we = 1; b_addr = at; b_wmask = enables;
    for (int w = 0; w < CW; w++) b_wdata[32*w +: 32] = prefix + at + w;
    do @(posedge clk); while (!b_rdy);
    for (int w = 0; w < CW; w++) if (enables[w]) expected[at+w] = b_wdata[32*w +: 32];
    @(negedge clk); b_req = 0;
  endtask
  task automatic send_write_a(input int at, input logic [31:0] value, input logic [3:0] enables);
    @(negedge clk); a_req = 1; a_we = 1; a_addr = at; a_wdata = value; a_be = enables;
    do @(posedge clk); while (!a_rdy);
    for (int b = 0; b < 4; b++) if (enables[b]) expected[at][8*b +: 8] = value[8*b +: 8];
    @(negedge clk); a_req = 0; a_we = 0;
  endtask
  task automatic drain;
    wait (wr_idle && rd_idle && got_a == sent_a && got_b == sent_b);
    @(negedge clk);
  endtask
  task automatic read_a(input int at);
    send_a(at); wait (got_a == sent_a); @(negedge clk);
  endtask
  task automatic read_b(input int at, input bit tag);
    send_b(at, tag); wait (got_b == sent_b); @(negedge clk);
  endtask
  task automatic scalar_write(input int at, input logic [31:0] value, input logic [3:0] enables);
    send_sw(at, value, enables); drain();
  endtask
  task automatic write_b(input int at, input logic [CW-1:0] enables);
    send_write_b(at, enables); drain();
  endtask
  initial begin
    int start_cycles, stream_cycles, stream_max, stream_bursts, old_reads, old_got, old_hp0, old_hp1;
    for (int i = 0; i < 2048; i++) begin
      memory_model.memory[i] = 32'h56000000 + i;
      expected[i] = memory_model.memory[i];
    end
    repeat (32) @(negedge clk); rst = 0;
    hold_bulk = 1;
    send_b(64, 1);
    repeat (80) @(negedge clk);
    read_a(1536);
    if (got_b == sent_b) $fatal(1, "bulk path was not blocked");
    $display("INDEPENDENT_METADATA_PASS");
    hold_bulk = 0; drain();
    if (ADAPTIVE_WEIGHTS) begin
      // A large metadata fill must bias a fresh weight burst away from HP1.
      @(negedge clk);a_flush=1;
      @(negedge clk);a_flush=0;hold_reads=1;
      send_a(512);
      wait(dut.lane_a_pending_beats[1]!=0);
      repeat(3)@(negedge clk);
      send_b(READ_CHUNKS*CW,0);
      if(last_weight_path!=0)$fatal(1,"scale fill did not bias weight traffic to HP0");
      hold_reads=0;drain();
      if(dut.lane_a_pending_beats[1]!=0)$fatal(1,"scale-fill work did not drain");
      $display("ADAPTIVE_WEIGHT_BALANCE_PASS");
    end
    if (STRIPE_WEIGHTS) begin
      // One consecutive weight stream must use BOTH ports, even when its first
      // port stops responding. HP1 fills its response RAM while HP0 is held;
      // the core must still see no response out of order.
      old_got = got_b;
      old_hp0 = memory_model.bursts[0]; old_hp1 = memory_model.bursts[1];
      hold_bulk = 1;
      // Adaptive routing may choose HP1 first; retain a forced HP0 prefix so
      // the ordered return path must buffer faster HP1 responses behind it.
      if(ADAPTIVE_WEIGHTS) send_b(64,1);
      fork
        begin for (int i = 0; i < STREAM_N; i++) send_b((i%16)*CW, 0); end
        begin
          wait (memory_model.bursts[0] > old_hp0 && memory_model.bursts[1] > old_hp1 && hp1_buffered != 0);
          repeat (16) @(negedge clk);
          if (got_b != old_got) $fatal(1, "striped read returned out of order");
          hold_bulk = 0;
        end
      join
      drain();
      // Wrap both response banks and the global order ring several times.
      for (int i = 0; i < 4*READ_DEPTH*READ_CHUNKS+19; i++) send_b((i%16)*CW, 0);
      drain();
      // A store on HP0 cannot overtake an older read issued through HP1. Younger
      // reads can queue behind the store while both memory responses are held.
      hold_reads = 1;
      if(ADAPTIVE_WEIGHTS)send_b(64,1);
      send_b(READ_CHUNKS*CW, 0);
      if(ADAPTIVE_WEIGHTS && last_weight_path!=1)
        $fatal(1,"write-fence test did not put the older read on HP1");
      send_write_b(READ_CHUNKS*CW, '1);
      send_b(READ_CHUNKS*CW, 0);
      repeat (12) @(negedge clk);
      hold_reads = 0; drain();
      $display("STRIPED_WEIGHTS_CONCURRENT_ORDERED_PASS");
    end
    write_b(32, '1);
    write_b(32, CW'(32'h55555555));
    for (int i = 0; i < 16; i++) scalar_write(32+i, 32'hd1020304+i, 4'(i));
    read_b(32, 0); read_b(32, 1); read_a(33);
    old_reads = read_bursts;
    read_a(38);
    if (read_bursts != old_reads) $fatal(1, "scale cache missed");
    memory_model.memory[33] = 32'h12345678; expected[33] = 32'h12345678;
    @(negedge clk); a_flush = 1;
    @(negedge clk); a_flush = 0;
    read_a(33);
    if (read_bursts != old_reads + 1) $fatal(1, "scale cache not invalidated");
    write_b(1024-CW, CW'(32'h81818181)); read_b(1024-CW, 1);
    scalar_write(1023, 32'h76543210, 4'b1010);
    read_a(1023);

    // Both halves of an aligned scale fill must return their own words, and
    // stores into either half invalidate the complete cached region.
    read_a(1440);
    old_reads = read_bursts;
    read_a(1448);
    if (read_bursts != old_reads + (A_CACHE_LINES == 1 ? 1 : 0))
      $fatal(1, "adjacent scale-line fill not reused");
    scalar_write(1449, 32'h8badf00d, 15);
    read_a(1448); read_a(1440);

    // A valid line, and a new fill, survive unrelated writes through BRESP.
    read_a(256);
    hold_b = 1;
    send_write_b(1536, '1);
    wait (WRITE_DEPTH > 1 ? (dut.g_path[0].u_bridge.b_wflight != 0 && dut.g_path[0].u_bridge.ws == 0) : dut.g_path[0].u_bridge.ws == 3);
    old_reads = read_bursts;
    read_a(256);
    if (read_bursts != old_reads || wr_idle) $fatal(1, "unrelated B write blocked cache hit");
    read_a(512);
    old_reads = read_bursts;
    read_a(512);
    if (read_bursts != old_reads) $fatal(1, "unrelated pending write poisoned a new fill");
    hold_b = 0; drain();
    if (WRITE_DEPTH > 1) begin
      hold_b = 1;
      send_write_a(1537, 32'h19283746, 15);
      wait (dut.g_path[HP_PORTS-1].u_bridge.a_wflight != 0);
      old_reads = read_bursts;
      read_a(512);
      if (read_bursts != old_reads) $fatal(1, "unrelated A write blocked cache hit");
      hold_b = 0; drain();
      hold_b = 1;
      send_write_a(512, 32'h61728394, 15);
      wait (dut.g_path[HP_PORTS-1].u_bridge.a_wflight != 0);
      old_reads = read_bursts;
      send_a(512);
      repeat (16) @(negedge clk);
      if (read_bursts != old_reads) $fatal(1, "overlapping A read passed BRESP fence");
      hold_b = 0; drain();
    end
    // An older overlapping write must make a fill uncacheable until BRESP,
    // even though WLAST has retired its address from the payload queue.
    hold_b = 1;
    send_write_b(832, '1);
    wait (WRITE_DEPTH > 1 ? (dut.g_path[0].u_bridge.b_wflight != 0 && dut.g_path[0].u_bridge.ws == 0) : dut.g_path[0].u_bridge.ws == 3);
    read_a(832);
    hold_b = 0; drain();
    old_reads = read_bursts;
    read_a(832);
    if (read_bursts != old_reads + 1) $fatal(1, "pending overlapping write allowed cached fill");
    // Keep the selected read beat stable while a later overlapping store commits.
    // Its old response is legal; caching it for a future read is not.
    @(negedge clk); a_flush = 1;
    @(negedge clk); a_flush = 0;
    force dut.g_path[HP_PORTS-1].u_bridge.m_axi_rready = 1'b0;
    send_a(1024);
    wait (m_axi_rvalid[HP_PORTS-1]);
    hold_b = 1;
    send_write_b(1024, CW'(1), 32'hcc100000);
    wait (WRITE_DEPTH > 1 ? (dut.g_path[0].u_bridge.b_wflight != 0 && dut.g_path[0].u_bridge.ws == 0) : dut.g_path[0].u_bridge.ws == 3);
    release dut.g_path[HP_PORTS-1].u_bridge.m_axi_rready;
    wait (got_a == sent_a);
    hold_b = 0; drain();
    old_reads = read_bursts;
    read_a(1024);
    if (read_bursts != old_reads + 1) $fatal(1, "overlapping store revived stale late fill");
    // A fully masked chunk is not a cache invalidation.
    old_reads = read_bursts;
    write_b(1024, '0); read_a(1024);
    if (read_bursts != old_reads) $fatal(1, "zero-mask write invalidated cache");

    if (READ_DEPTH > 1 && A_CACHE_LINES > 1) begin
      // Probe a store still queued behind older reads, before AW can start.
      // Only word 1536 changes; A selects another line in the same region.
      hold_reads = 1;
      send_b(128, 1);
      wait (dut.g_path[0].u_bridge.b_flight != 0);
      send_write_b(1536, CW'(1), 32'hcd100000);
      send_a(1544);
      wait (dut.g_path[HP_PORTS-1].u_bridge.a_flight);
      if (dut.g_path[HP_PORTS-1].u_bridge.a_cacheable) $fatal(1, "queued overlapping write missed by fill probe");
      hold_reads = 0; drain();
      old_reads = read_bursts;
      read_a(1544);
      if (read_bursts != old_reads + 1) $fatal(1, "queued store allowed stale cache fill");
      read_a(1536);
    end

    // A store to the previously cached region on the final fill beat must
    // not cancel the new, unrelated cached region being installed that edge.
    read_a(256);
    send_a(1024);
    wait (m_axi_rvalid[HP_PORTS-1] && m_axi_rlast[HP_PORTS-1]);
    hold_b = 1;
    send_write_b(256, '1);
    wait (got_a == sent_a);
    old_reads = read_bursts;
    read_a(1024);
    if (read_bursts != old_reads) $fatal(1, "old-region store cancelled unrelated completing fill");
    hold_b = 0; drain();
    $display("ADDRESS_AWARE_CACHE_PASS");
    if (WRITE_DEPTH > 1) begin
      hold_b = 1;
      for (int i = 0; i < WRITE_DEPTH; i++) send_sw(1504+i, 32'h24680000+i, 15);
      wait (memory_model.g_port[1].wn == WRITE_DEPTH);
      if (wr_idle) $fatal(1, "pipelined writes lost their outstanding responses");
      // Independent reads must continue while all BRESP credits are occupied.
      read_b(128, 0);
      hold_b = 0;
      drain();
      // A same-port read must wait for the older write's BRESP.
      hold_b = 1;
      send_write_b(1536, '1);
      wait (dut.g_path[0].u_bridge.b_wflight != 0);
      old_reads = read_bursts;
      send_b(1536, 1);
      repeat (20) @(negedge clk);
      if (read_bursts != old_reads) $fatal(1, "B read passed its port's pending write");
      hold_b = 0;
      drain();
    end

    // Queue more than a ring's worth of tagged reads. Hold responses initially:
    // an implementation which waits for each RLAST cannot fill the read credits.
    start_cycles = cycles;
    hold_reads = 1;
    old_reads = read_bursts;
    fork
      begin
        for (int i = 0; i < STREAM_N; i++) send_b((i % 16) * CW, 1'(i));
      end
      begin
        wait (read_bursts - old_reads >= READ_DEPTH);
        repeat (8) @(negedge clk);
        if (rd_idle) $fatal(1, "read idle with queued responses");
        hold_reads = 0;
      end
    join
    drain();
    stream_cycles = cycles - start_cycles;
    stream_bursts = read_bursts - old_reads;
    if (READ_CHUNKS > 1 && stream_bursts >= STREAM_N)
      $fatal(1, "contiguous reads were not combined");
    stream_max = max_read_pending;
    if ((!VENDOR_PATH && max_read_pending < READ_DEPTH) || max_read_pending < 1)
      $fatal(1, "read credits not filled: %0d", max_read_pending);

    // A and B requests and data can progress together, preserving each port's
    // ordering even when local A cache hits bypass outstanding B bursts.
    fork
      begin for (int i = 0; i < 12; i++) send_b((16+i) * CW, 1'(i)); end
      begin for (int i = 0; i < 12; i++) send_a(768 + 8*(i/3)); end
    join
    drain();

    // Consecutive chunks on opposite sides of a 4-KiB boundary cannot merge.
    send_b(1024-CW, 0); send_b(1024, 1); drain();

    // A stopped/flush-invalidated miss must not refill a stale scale cache later.
    // Force a miss even when a larger cached region already contains word 832.
    @(negedge clk); a_flush = 1;
    @(negedge clk); a_flush = 0;
    hold_reads = 1;
    old_reads = read_bursts;
    send_a(832);
    wait (read_bursts == old_reads + 1);
    @(negedge clk); a_flush = 1;
    @(negedge clk); a_flush = 0; hold_reads = 0;
    drain();
    old_reads = read_bursts;
    read_a(832);
    if (read_bursts != old_reads + 1) $fatal(1, "late A response undid flush");

    // A pending scalar BRESP must not stall independent B reads. A dependent
    // cross-port read is sent only after drain(), as the slice's contract requires.
    hold_b = 1;
    send_sw(1, 32'hddccbbaa, 15);
    wait (m_axi_bready);
    for (int i = 0; i < 4; i++) send_b(128 + i*CW, 1'(i));
    wait (got_b == sent_b);
    if (wr_idle) $fatal(1, "pending write lost from wr_idle");
    hold_b = 0; drain();
    read_a(1);

    // Read -> write -> read to the same chunk, all queued without host fences.
    // The first read sees old data, the second new data, even with a late response.
    hold_reads = 1;
    send_b(512, 0);
    send_write_b(512, '1);
    send_b(512, 1);
    repeat (12) @(negedge clk);
    hold_reads = 0; drain();

    // The optional A scalar-write interface has the same ordering guarantee.
    hold_reads = 1;
    old_reads = read_bursts;
    send_a(896);
    wait (read_bursts == old_reads + 1);
    send_write_a(896, 32'h11223344, 4'b0101);
    send_a(896);
    repeat (12) @(negedge clk);
    hold_reads = 0; drain();
    // Queued scalar writes wrap their ring and remain busy until every BRESP.
    for (int i = 0; i < 20; i++) send_sw(1024+i, 32'hace00000+i, 4'(i));
    drain();
    for (int i = 0; i < 2048; i++)
      if (memory_model.memory[i] !== expected[i]) $fatal(1, "memory differs %0d", i);
    if (error) $fatal(1, "unexpected AXI error");
    inject_r_error = 1; read_b(32, 1); drain();
    if (!error) $fatal(1, "AXI read error not recorded");
    @(negedge clk); rst = 1;
    repeat (32) @(negedge clk); rst = 0; inject_r_error = 0;
    if (error) $fatal(1, "error did not reset");
    inject_b_error = 1; scalar_write(1, 42, 15);
    if (!error) $fatal(1, "AXI write error not recorded");
    $display("PS_DRAM_PIPELINE depth=%0d cycles=%0d max_reads=%0d width=%0d chunks=%0d bursts=%0d", READ_DEPTH, stream_cycles, stream_max, AXI_DATA_WIDTH, STREAM_N, stream_bursts);
    $display("PS_DRAM_PROTOCOL_PASS");
    $finish;
  end
  initial begin #1000000; $fatal(1, "timeout"); end
endmodule
