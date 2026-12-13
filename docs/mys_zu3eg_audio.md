# LFM2.5-Audio-1.5B Q4 on the MYIR ZU3EG

For automatic startup after power-on, use the generated SD `BOOT.BIN` described
in [the FZ3B SD-boot guide](mys_zu3eg_sd_boot.md).

The desktop UI uses an onboard inference service. It sends PCM recordings and
UTF-8 text to Arm and receives reply text and spectral audio features. Arm owns
the model state, tokenization, generation loop and input audio transforms.
Neural kernels execute on the existing 200 MHz openTPU PL image. The PC converts
the spectral output to PCM through streaming inverse STFT.

`tools.zu3eg.audio` retains the earlier PC-driven implementation for numerical
comparisons. The measurements recorded under that implementation describe
the earlier deployment.

The downloaded assets are read from `../PARS/build/lfm25_audio_1_5b_q4/`.
PARS files are unchanged. Generated C, native images and validation artifacts live
in `build/zu3eg/lfm25_audio_20261208/`.

## Resident scheduling update, 2026-12-12

The current UI uses the resident image and Arm service in
`build/zu3eg/lfm_board/`. The qualified D64/MCOLS2 bitstream, 200 MHz clock,
65,536-word TMEM, 4,096-instruction IMEM and weight precisions are retained.
The changes below improve the programs and runtime schedule.

- Speech attention retains FP32 Q/K/V, scores and probabilities in TMEM.
  Q/K normalization, RoPE, all heads and softmax run in one program. Multirow
  reductions process both query rows and entire output columns together.
- Each speech MLP combines RMSNorm, gate/up/down projections, SwiGLU and the
  residual. Gate/up projections for the next chunk run ahead of the current
  VPU activation. The original 1,024-column activation quantizers and FP32
  accumulation order are preserved.
- Short convolutions retain their causal history in PL between six-row
  batches. Vector tails select the largest fitting prepared batch, including
  large scalar-bias batches used by the encoder.
- Two Arm staging slots let input preparation and output consumption overlap
  the next PL projection. ARG7 selects the slot, so successive batches reuse
  IMEM. External monitor runs and CSR writes invalidate this cache.
- Language decoder and vocabulary head share one program when IMEM permits.
  Depthformer input preparation, bias addition, previous-codebook lookup and
  normalization/RoPE constants remain in PL. Decoder hidden states pass directly
  to the depth projection without an Arm copy.
- Synthesis starts after four codec frames, then processes each new frame.
  This advances phrase delivery while retaining the native 12.5-frame/s audio
  rate. Ethernet polling has a bounded transmit budget so small PL jobs can be
  retired promptly. PC waveform reconstruction continues while PL generates.

The complete typed request was repeated with empty history and resident weights.
The exact prompt was `How can artificial intelligence run on a device with limited memory?`.
All schedules produced the same 435 decoder steps, 328 audio frames and
26.24-second waveform, with identical text, codec indices and every PCM sample.

| Measurement | Previous schedule | Current schedule |
| --- | ---: | ---: |
| Complete request | 71.81 s | about 61.5 s |
| First phrase PCM ready | 9.74 s | about 8.27 s |
| Language prefill | 1.52 s | 1.52 s |
| Language decode | 36.75 s | 36.75 s |
| Depthformer | 17.03 s | 16.93 s |
| Speech synthesis, Arm/PL plus PC reconstruction | 16.4 s | about 6.2 s |
| PL execution | 67.39 s | about 59.97 s |
| Language decoder PL throughput | 11.84 steps/s | 11.84 steps/s |

The first-phrase measurement describes PCM delivery to the UI. The UI's
eight-second speaker prebuffer still applies. PC reconstruction overlaps
board work, so stage times should not be added to infer request wall time.
Dependent language/codebook generation and the shared MXU/VPU still constrain
overlap and can leave pauses during playback.

A separate encoder regression replayed the saved 4.75-second microphone input
with a 24-step reply cap. Encoder time fell from 15.315 s to 2.830 s, and request
time from 23.146 s to 10.279 s. Its text, codec indices and PCM matched exactly.
The reply cap makes this an encoder regression, separate from the complete
typed-request measurement above.

Physical kernel checks measured 233,306 to 42,270 cycles for full-window speech
attention, 335,434 to 198,122 cycles for a six-row speech MLP, and 1,808,385 to
148,347 cycles for a 64×64 by 64×127 encoder attention product. All outputs
matched bit for bit. Speech-attention port-B wait cycles fell from about
2,850 to 146. The retained bitstream exposes run/cycle and port counters;
its detailed unit-activity counters are unconnected and reported unavailable.

Profiles, tuning comparisons and original assets are retained under
`build/zu3eg/lfm_board/scheduling_*`. Run the default complete profile with:

```bash
/home/mahdi/miniconda3/envs/torch-specific/bin/python \
  -m tools.zu3eg.profile_board_audio \
  --out build/zu3eg/lfm_board/my_scheduling_profile
```

`--audio PATH --prompt ''` profiles a recording. Diagnostic options
`--synthesis-batch` and `--synthesis-first` compare codec-frame schedules;
zero selects the firmware defaults. One-, four- and eight-frame schedules
were checked against the same complete output. Every reply still uses the
normal voice playback speed. The launcher `./tools/zu3eg/voice_ui.sh` selects
the current deployment automatically.

## Run

With the accelerator and Ethernet monitor running at `172.16.142.169`, use:

```bash
./tools/zu3eg/audio.sh \
  --audio ../PARS/build/lfm25_audio_1_5b_q4/upstream/samples/audio/woodworks_question.wav \
  --prompt 'Please give just one short slogan.' \
  --output build/zu3eg/lfm25_audio_20261208/my_answer.wav
aplay build/zu3eg/lfm25_audio_20261208/my_answer.wav
```

Replace `--audio` with your PCM WAV. The optional text is appended to the spoken
question. Text input without a WAV works via `--prompt`. The launcher uses the
`torch-specific` conda interpreter; `AUDIO_PYTHON` can override its path.

The following comparison options apply to `python -m tools.zu3eg.audio`.
`--generic-decoder` and `--generic-depth` select
the C graph with FPGA projection callbacks for diagnosis. `--baseline` selects
the original matrix/graph schedule. `--cpu-reference` explicitly selects the CPU
validation library; it is never an automatic fallback.

The native language vocabulary head defaults to INT8. Try the INT4 head on
the same hardware with this command.

```bash
python -m tools.zu3eg.audio --native-head-format int4 --prompt 'What is an FPGA?'
```

The INT4 head has a separate prepared model cache. The JSON report records
the selected precision as `native_head_format`. `tools.zu3eg.profile_audio`
accepts the same option for a fixed-input comparison.

Use `--repeat 2` to run the same independent request twice while keeping weights,
images and compiled programs loaded. The second result gets an `_repeat2` suffix.
Each request starts with cleared language recurrent state and the same sampling
seed. The Python `run(options, model=..., tokenizer=...)` API also supports a
persistent model supplied by the caller.

Each response writes a WAV, `.codes.npy` and `.json`. The report separates model
load, prefill, decoder-only throughput, mixed speech generation, synthesis and
per-stage device cycles. `language_decode.wall_tokens_per_second` excludes the
depthformer and other speech-stage time. A mixed generation step is a text token
or an audio frame, including control/end events. Each audio frame contains eight
codebook indices and represents 80 ms of speech.

The original CLI audio profile accepts 512 mel frames (approximately 5.1 seconds
of input), 128 positions per embedding call and 128 output codec frames
(10.24 seconds).
Longer conversation prompts are embedded in chunks. The native language cache
holds 512 positions. Defaults are `--max-new 192`
mixed generation steps and `--max-audio-frames 128`. Capacity limits are enforced;
`stop_reason` and `turn_complete` distinguish natural completion from truncation.

## Desktop voice chat

For a laptop without Vivado, use the Linux/Windows installers described in
[INSTALL_VOICE.md](../INSTALL_VOICE.md). They set up the private environment,
desktop dependencies, persistent Ethernet and an Ethernet-only launcher.

Install the UI's Python dependencies in a standard 64-bit Python 3.10-3.13 environment with:

```bash
python -m pip install -r tools/zu3eg/requirements-voice.txt
```

The requirements keep the original NumPy pin through Python 3.12 and select
NumPy 2.2.6 for Python 3.13. Waveform
reconstruction uses Python, vectorized NumPy and SciPy inverse FFTs. The UI
requires no local C compiler or custom waveform shared library. On another
laptop, install these dependencies from wheels with
`python -m pip install --only-binary=:all: -r tools/zu3eg/requirements-voice.txt`.

From the repository root, start the Python desktop app with:

```bash
./tools/zu3eg/voice_ui.sh
```

The launcher uses `torch-specific`, including its installed PySide6, and connects
to the FPGA at `172.16.142.169:8020`. It checks the wired route and the accelerator
before opening the window. The session verifies the Arm firmware identity,
loads the prepared board image into DDR when needed, and registers it with
the service. On this workstation, it adds `172.16.142.168/24` to
the active `enp45s0` connection when needed. If the port has no active profile,
it creates a temporary direct connection with no default route.
`OPENTPU_VOICE_IFACE` selects a different wired port.

The inference worker starts its Qt event loop through a Python `QThread.run`
method. This keeps one CPython thread state alive across Connect, Send and
Disconnect, including native audio calls. A plain Qt-created event loop retired
the thread state after each slot, exposing a native crash when Send reacquired
it. Regression checks cover thread-state lifetime and GUI thread affinity.
FFT modules and shared window tables initialize on the main Python thread before the Qt
application starts, and shutdown joins the worker before Python finalization.
The launcher enables Python fault tracing for any future native crash.

If the direct FPGA service is unavailable, the launcher uses JTAG to restore the
verified 200 MHz accelerator and Ethernet monitor, then checks the route again.
A working board skips programming. Close other model demos before starting the
UI. Keep the Ethernet and USB JTAG cables connected for automatic recovery.
The normal board boot firmware must initialize DDR after power-on. If the
debugger remains stuck, power-cycle the board before retrying. Setup logs are in
`build/zu3eg/voice_ui_setup/`.

After loading, choose the microphone and speaker, click **Record**, and click
**Stop & send** when finished. Recording automatically sends after five seconds.
The reply text appears token by token as the model generates it. The default
**LFM voice, early phrases** collects eight seconds of ready audio, or the
whole reply if it ends sooner. It plays complete phrases at normal speed as
more of the reply generates. **LFM voice, continuous** plays the complete
reply as one uninterrupted clip at normal speed.
**Choose WAV** and typed messages are also supported. Optional typed instructions
accompany the voice message. Use **Stop playback** to silence the speaker,
or **Stop reply** to cancel at the next FPGA operation boundary.

For clips shorter than three seconds, LFM first recognizes the words using the
FPGA decoder, then uses the transcript and the same speech features to answer.
The user message shows what LFM heard and lets you replay the original recording.
The app flags a silent microphone recording before sending it.
Replaying a 2.4-second microphone clip that previously got an "I didn't catch
that" reply produced a matching transcript and a spoken answer. Recognition took
3.46 seconds on that clip. The follow-up repeated the recorded greeting. Both
turns used the physical FPGA with zero CPU matrix fallbacks.

The model stays loaded between messages. Recent user speech features and response
text are retained within the 1,280-position language context. The context indicator
shows when older turns are removed to make room for the next reply.
**New chat** clears conversation memory without reloading weights.
The reply limit counts text tokens in two-word mode and mixed text/audio events
with LFM voice. The UI defaults to 768 steps and caps native audio at 500 codec
frames (40 seconds). The status
distinguishes speech, context and reply limits. The app shows inference timings
after each response.

Recordings, reply WAVs and timing reports are saved under
`build/zu3eg/lfm25_audio_20261208/voice_40s/voice_chats/`. LFM voice also saves the codec
indices. The app opens the microphone only when Record is clicked. The launcher
accepts `--address`, `--output-directory`, `--no-connect` and `--no-autoplay`.
The last option starts the app with automatic playback off.
`--no-connect` leaves the external setup to the user. A custom `--address`
connects using the existing network configuration and skips local JTAG setup.

The UI uses the C profile in `build/zu3eg/lfm25_audio_20261208/voice_40s/`.
This command rebuilds it from the local model files.

```bash
.venv/bin/python -u -m tools.zu3eg.build_audio \
  --out build/zu3eg/lfm25_audio_20261208/voice_40s \
  --codec-frames 500 --cache-capacity 1280
```

The hardware check synthesized 500 codec frames in both complete-buffer and
incremental modes. Both produced 960,000 samples at 24 kHz with identical
synthesis features and zero CPU matrix fallbacks. The decoder also ran beyond
position 512 and at position 1,279 on the existing 200 MHz bitstream.
Results are in `voice_40s/long_reply_validation/` under the deployment directory.

The UI can be verified without microphone capture or playback using the bundled
sample. This runs a voice question and a follow-up on the actual FPGA, then exits:

```bash
QT_QPA_PLATFORM=offscreen ./tools/zu3eg/voice_ui.sh \
  --smoke-test ../PARS/build/lfm25_audio_1_5b_q4/upstream/samples/audio/woodworks_question.wav \
  --smoke-prompt 'Please give just one short slogan.' \
  --smoke-followup 'Repeat just the slogan you suggested.' \
  --quit-after-reply --no-autoplay
```

Focused UI, conversation and microphone-format tests use the same interpreter:

```bash
/home/mahdi/miniconda3/envs/torch-specific/bin/python -m pytest -q \
  tests/test_zu3eg_voice.py tests/test_zu3eg_voice_ui.py
```

All 25 focused voice/UI tests and the 101 runtime checks pass. The
physical-board UI check produced the same first-turn WAV bytes as the optimized
terminal demo, then correctly repeated the previous slogan in a second turn.
The second prompt used 130 positions, exercising chunked embedding beyond the
128-position per-call limit. Both turns completed naturally with zero CPU matrix
fallbacks. The warm follow-up measured 11.24 decoder tok/s and took 17.71 seconds
for a 3.76-second spoken reply. The first turn took 28.22 seconds after connection,
including the speech/synthesis weight uploads, and measured 9.47 decoder tok/s.
Reports and screenshots are under `voice_chats/ui_smoke/` and
`voice_ui_smoke.png` in the deployment directory. The app initializes torchaudio
before Qt's audio backend and loads the Python 3.10 typing backport before Qt's
signature support, avoiding native startup and annotation-import failures in
this environment.

The incremental phrase decoder keeps the previous two convolution inputs and a
30-position attention window for each relevant layer. It processes new codec
frames on a speech worker and shares the FPGA with generation through a FIFO
queue of bounded transactions. All learned projections use the FPGA. The
worker also reconstructs only the new STFT windows. It holds the overlapping
tail and releases audio at pauses of at least 340 ms or at the end of the reply.
The speaker joins ready phrases into a complete PCM buffer. Long quiet edges
are shortened in playback, and the saved WAV keeps the full native output.

`build_audio` builds `model_streaming.so` for the new path along with the main
model library. An existing prepared UI deployment can add it with:

```bash
.venv/bin/python -c 'from tools.zu3eg.build_audio import DEFAULT_VOICE_OUT, build_streaming_detokenizer; build_streaming_detokenizer(DEFAULT_VOICE_OUT)'
```

The report's `speech_synthesis_overlapped` flag identifies the new path.
Generation and synthesis stage times can overlap, so use `wall_seconds` for
the total and a speaker timestamp for playback latency.

On the matched 4.35-second recording, the 12.32-second reply finished playing
at 56.62 seconds after Send, down from 73.80 seconds. Playback started at
43.95 seconds with buffering, and its elapsed span exceeded the WAV duration
by 0.36 seconds. The earlier early-phrases run started at 36.61 seconds and
spent 24.87 seconds outside the WAV duration after it started. The new
detokenizer took 7.69 seconds of stage time versus 29.52 seconds earlier,
with identical saved PCM and zero CPU matrix fallbacks. See
`voice_20s/smooth_overlap_profile/profile.json` in the deployment directory.

In the early-phrases check, the same 5.12-second reply played in two complete
buffers. Playback started 3.47 seconds before the turn finished, and both
buffers drained with 0.13 seconds between them. The saved PCM and codec indices
matched the previous reply. A subsequent turn played continuously with the
same PCM and twelve word cues. See `voice_chats/clear_early_validation/check.json`.

The continuous playback check replayed the recording that previously caused
breaks. It buffered the 4.72-second native reply, then played it through with
zero speaker underruns and twelve word cues. The PCM and codec indices matched
the earlier native reply exactly. The buffer was ready 27.18 seconds after
sending the recording. See `voice_chats/continuous_word_validation/check.json`.

## Measured results

The same 4.9039375-second woodworking question and brief-slogan instruction were
used before and after optimization. The replies have different natural wording
and length, so generation-rate comparisons normalize by output steps/frames.
The optimized reply completed naturally and produced **5.04 seconds of mono
24-kHz speech**:

> Handcrafted Woodworking, Timeless Quality. Does that capture the vibe you want?

| Measurement | Initial implementation | Optimized |
| --- | ---: | ---: |
| Fixed full-head decoder, wall tok/s | 3.32 | 10.01 |
| Fixed full-head decoder, device tok/s | 5.91 | 10.64 |
| Decoder during speech, wall tok/s | not isolated | 11.57 |
| Decoder during speech, device tok/s | not isolated | 11.90 |
| Mixed generation steps/s | 1.052 | 7.599 |
| Audio frames/s during generation | 0.792 | 5.632 |
| First request wall time | 359.80 s | 39.73 s |
| Request with model already loaded | not measured | 21.33 s |

The fixed decoder comparison feeds the same embedding and always computes the
text head. Speech-mode decoding skips vocabulary logits when the next event is
audio, so its rate is higher. The optimized first-request measurement includes
loading prepared native image caches and board uploads; first-ever image creation
is additional one-time work. The second request uploaded **zero weight bytes**.
Its generation phase took 11.19 seconds for 85 mixed output events.

This is a **7.22x mixed-generation-rate improvement** and a **3.02x fixed-decoder
wall-rate improvement**. Both final requests produced byte-identical WAVs and
identical codec indices. They also match the independently checked earlier native
run's WAV. CPU ASR with the original Q4 ONNX model recovered the slogan and reply,
with `catch` recognized where the model's text says `capture`; this is an
intelligibility check, not a general speech-quality benchmark.

The implementation is **not real-time speech**. Timing depends on context,
reply length, model/image cache state and host load. No FPGA clock overrun or
unqualified bitstream was used. The comparison record is
`optimization/comparison.json`; complete requests are `optimized_speech.json`
and `optimized_speech_repeat2.json` in that directory.

## Execution placement and precision

| Component | PL | Arm PS |
| --- | --- | --- |
| Speech encoder / adapter | Learned projections, convolutions, normalization, attention products, softmax and supported vector operations | Tensor layout, masks, casts and the graph's Erf operation |
| Text / audio embedding | Audio embedding summation | Packed lookup, dequantization and feature insertion |
| LFM2 decoder | Projections, MLP, RMSNorm, RoPE, attention, convolution/state updates and INT8 or INT4 vocabulary head | Input preparation and sampling/control |
| Depthformer | Depth projection, input bias, previous-codebook lookup, all six transformer layers, selected INT8 codebook head | Sampling/control |
| Audio detokenizer | Q4 projections, RMSNorm, short convolutions, attention products and softmax, RoPE, SwiGLU, embedding averaging and biases | Embedding lookup and history addressing |
| Audio frontend | — | Resampling and mel spectrogram |

The PC reconstructs the waveform, converts PCM, finds phrase boundaries, captures
and plays audio, displays text, and saves files. The output path uses batched
SciPy inverse FFTs and NumPy overlap-add, with cached Hann windows and
normalization tables. Each spectral frame is processed once. The final
half-window is flushed before the reply is marked complete.
The onboard client imports no neural model runtime. Image creation and PL program compilation
are deployment preparation on the PC. During a reply, the network carries raw
media, spectral features, text, status and cancellation.

Prepare the larger C profile and board image with these commands.

```bash
.venv/bin/python -u -m tools.zu3eg.build_audio \
  --out build/zu3eg/lfm25_audio_20261208/voice_40s \
  --codec-frames 500 --cache-capacity 1280
/home/mahdi/miniconda3/envs/torch-specific/bin/python -u \
  -m tools.zu3eg.board_audio_build
```

The board image, deployment manifest and standalone A53 ELF are in
`build/zu3eg/lfm_board/`. The builder uses the existing standalone lwIP BSP.
`--firmware-only` rebuilds the Arm service and its supplementary PL programs
from an existing board image. The loader checks the firmware identity before
reusing a model in DDR. Reproduction records belong with that deployment.

For a terminal request through the same service, use this command.

```bash
/home/mahdi/miniconda3/envs/torch-specific/bin/python -u \
  -m tools.zu3eg.board_audio --prompt 'Say hello briefly.'
```

The generated encoder's original floating-point convolutions use native INT8
MXU weights or FP32 VPU depthwise products. Its attention activation products
use FP32 VPU reductions. The checkpoint's packed Q4 learned matrices retain
the existing native conversion. Arm handles operations that the current
compiler and ISA do not lower, including byte BPE, integer tensor indexing,
random sampling, Erf and audio transforms.

Language and depthformer images are generated directly from the official native
checkpoint into openTPU INT4 layer weights. The vocabulary and codebook heads
default to INT8. The C speech/synthesis path
converts the existing packed Q4/Q8 export into native MXU formats. Activations and
KV caches use native block-scaled INT8; vector calculations and convolution state
are FP32. Scale formats, cache quantization and sum order introduce numerical
differences from the original ONNX/C implementation. Native board outputs are
checked against their exact ISA semantics, rather than claiming FP32 equivalence.

The host INT4 search is implemented in `audio_quant.c`, independently parallel
by row and without fast-math/contraction. Tests verify that its packed values and
scale bytes match the NumPy search. This removes the approximately 176 seconds
spent in the initial profile's NumPy quantizer. Native image files are checksum
verified and keyed by checkpoint/layout/configuration/quantizer identity.

The full decoder now takes one FPGA program per generation token. Vocabulary
heads are omitted for intermediate prefill and audio-only steps. Compilation of
the next body overlaps execution; a shared head suffix avoids compiling a second
body. Prompt runs use up to four rows. Hardware loops over layers, KV heads
and query tiles fit four-row programs into the existing 4,096-instruction IMEM
through the 512-position context. Each batch stays within its 64-position
attention block and uses the causal mask for each row.

On the qualified 200 MHz bitstream, the saved 79-token voice prompt took
3.35 seconds of FPGA prefill time, down from 3.50 seconds. Extending the prompt
to 320 tokens reduced prefill from 20.30 to 13.46 FPGA seconds and from 198
to 80 launches. Both comparisons produced identical logits, hidden states and
recurrent state. On a fixed 40-step text decode, the INT4 vocabulary head
raised FPGA throughput from 10.63 to 10.96 tokens/s. The two heads selected
the same highest-scoring token at 39 of 40 positions on the fixed sequence.
See `voice_20s/prefill_head_bench/comparison.json` in the build directory.

The depthformer takes eight native transformer programs plus one shared depth
projection per frame, replacing hundreds of projection callbacks. Static
codebook heads are resident; they are selected by index instead of hashing/copying
their full contents every step. The C fallback also omits the unselected
projection branch after codebook zero.

Synthesis skips padded FPGA rows and computes only the causal 30-position
attention window consumed by the graph. The consumed STFT features are bit-identical
to the saved original C graph. The focused synthesis comparison improved from
6.27 to 2.83 seconds with 2961 rather than 6016 FPGA launches for the same 63 frames.
`detokenizer_check.json` records that check.

Native model regions and generic projection scratch/weights occupy separate,
bounded DDR ranges. The final allocation is 888987648 bytes. The application takes
exclusive ownership of accelerator DDR and replaces any previously loaded Qwen
model. There is no CPU projection fallback on execution or transport errors.

## Firmware, build and validation

After a board power cycle, follow the guarded PS-clock/JTAG/network setup in
[the board guide](mys_zu3eg_jtag_128_16.md#8-connect-jtag-and-check-the-initialized-ps),
then select this retained hardware and the updated Ethernet monitor:

```bash
export HW="$PWD/build/zu3eg/address_cache_20261105/hardware"
.venv/bin/python -u -m tools.zu3eg.program_board --hardware "$HW" \
  --out build/zu3eg/lfm25_audio_20261208/bringup
.venv/bin/python -m tools.zu3eg.build_ethernet \
  --workspace build/zu3eg/wide_128_16/ethernet/workspace
.venv/bin/python -u -m tools.zu3eg.boot_ethernet \
  --workspace build/zu3eg/wide_128_16/ethernet/workspace \
  --out build/zu3eg/lfm25_audio_20261208/ethernet/boot --reset-apu
```

Protocol version 2 adds a combined upload/run/read operation. Its parser handles
fragmented headers/descriptors and validates all physical DDR ranges before
writing. Execution is never automatically replayed after a timeout. Original
read/write/run operations remain compatible. The lwIP receive/send windows are
65535 bytes, with a 1-MiB memory arena and larger segment/pbuf pools. The BSP is
rebuilt when these options change; the application also works with the older
monitor through the slower legacy transport.

Build the C library using the existing local PARS exporter:

```bash
.venv/bin/python -u -m tools.zu3eg.build_audio
.venv/bin/python -m pytest -q tests/test_zu3eg_audio.py tests/test_zu3eg_monitor.py \
  tests/test_zu3eg_ethernet.py tests/test_zu3eg_build.py \
  tests/test_lfm2.py::test_chunked_ffn_and_large_query_groups_fit_small_act_ram \
  tests/test_lfm2.py::test_tiny_chunked_prefill_is_bit_exact
.venv/bin/python -m tools.zu3eg.check_audio --kernel resident
```

All **96 focused checks pass**. A broader LFM sweep earlier skipped checkpoint
tests because `models/LFM2.5-230M` was unavailable, and RTL tests because Verilator
was not on that environment's path. The downloaded audio model was exercised on
the physical board. The FPGA bitstream/clock/resources are unchanged.

The native verification contains **14 bit-exact ISA checks**: five language
positions, four-token prefill, and all eight depthformer codebooks. To repeat the
captured-output comparison using the conda environment:

```bash
./tools/zu3eg/audio.sh --help
/home/mahdi/miniconda3/envs/torch-specific/bin/python -u -m tools.zu3eg.check_audio_native \
  --profile build/zu3eg/lfm25_audio_20261208/optimization/native4
```

`profile_audio.py` records cold/warm stage timings and cProfile output;
`bench_audio_kernels.py` compares schedules with identical resident weights;
`bench_audio_detokenizer.py` checks synthesis against the archived C library.
The original baseline results remain under the main deployment directory and
`optimization/baseline/`.

Upstream protocol references:
[Liquid Audio generation](https://github.com/Liquid4All/liquid-audio/blob/main/src/liquid_audio/model/lfm2_audio.py),
[audio frontend](https://github.com/Liquid4All/liquid-audio/blob/main/src/liquid_audio/model/conformer/processor.py),
[official model](https://huggingface.co/LiquidAI/LFM2.5-Audio-1.5B).
