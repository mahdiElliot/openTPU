"""One continuous, staged MXU-to-VPU teaching example for the architecture deck."""


def add_worked_example_slides(*, base, card, text, rect, line, takeaway, center):
    """Use the deck's drawing helpers so the example keeps its visual style."""
    row_a = [1] * 128
    row_b = [2] * 128
    weight_rows = [[1] * 64 + [2] * 64, [1] * 128]
    outputs = [[sum(a * w for a, w in zip(row, weights))
                for weights in weight_rows] for row in (row_a, row_b)]
    values = [v for row in outputs for v in row]
    bias = [1, 2, 3, 4]
    added = [v + b for v, b in zip(values, bias)]
    common_note = (
        'One continuous explanatory example, not a Qwen tensor or a cycle trace. '
        'INT8 M=2,K=128,N=2, unity effective scales; the 64x2 PE design is unchanged. '
        'ACT row A contains128 ones; row B contains128 twos. '
        'Weight row0 contains64 ones followed by64 twos; weight row1 contains128 ones. '
        'Completed output matrix, activation-major: [[192,128],[384,256]]. '
        'Assume MM output row stride ors=2 and TMEM base0: word0=A/output0, '
        'word1=A/output1, word2=B/output0, word3=B/output1. '
        'Bias at16..19=[1,2,3,4]; vector ADD to32..35=[193,130,387,260]. '
        'Each column has8 independent8-PE groups. Column ends rescale/combine8 group sums '
        'and retain48-bit outputs across K blocks. To make the displayed totals literal accumulator '
        'contents, choose INT8 UNIT weights and all activation offsets da=16 with Sa=65536: '
        'B=2^(16-0-16)=1, Sw=1, and Sa*2^-16=1. This is a legal teaching representation, '
        'not a trace of the production quantizer. Pipeline skew, instruction latency and '
        'memory arbitration are omitted. The same register shown at different times is not replicated hardware. '
        'Sources: rtl/mem/otpu_actram.sv; rtl/mxu/otpu_mxu.sv; '
        'rtl/tech/xilinxus/otpu_tech_dsp.sv; rtl/vpu/otpu_vpu.sv; rtl/mem/otpu_tmem.sv. '
    )

    def stage(number, title, note):
        return base(title, f'Continuous example · {number} / 11',
                    'INT8 teaching example; effective scales = 1; stages are not clock cycles',
                    common_note + note)

    # First establish the input and the target; no group arithmetic yet.
    s = stage(1, '1. Start with two input rows in ACT SRAM',
              'The first six stages compute output0 using weight row0. '
              'The first block covers inputs0..63; the second covers64..127. '
              'Row A maps to PE column0, row B to column1. Columns are not output weight rows.')
    text(s, .82, 1.43, 11.7, .45,
         'First goal: compute one output for row A and one output for row B.', 24, 'blue', True)
    for y, row, number, col in ((2.24, 'A', 1, 0), (3.93, 'B', 2, 1)):
        text(s, .85, y + .10, 1.65, .9, f'Row {row}\nColumn {col}', 22, 'green', True)
        card(s, 2.63, y, 4.33, 1.25, 'First block: inputs 0–63',
             f'64 values, each equal to {number}', 'green', title_size=22, body_size=24)
        card(s, 7.63, y, 4.33, 1.25, 'Second block: inputs 64–127',
             f'64 values, each equal to {number}', 'green', title_size=22, body_size=24)
    text(s, .95, 5.73, 11.4, .48,
         'Weight row 0: first 64 weights = 1; next 64 weights = 2.', 24, 'blue', True)
    takeaway(s, 'Both activation rows remain in ACT SRAM while the weight blocks stream through the PEs.')

    # Begin with two visible PEs per column, with all operands in the equations.
    s = stage(2, '2. One PE adds its product to the incoming sum',
              'Only PE0 and PE1 of group0 are expanded. All weights in the first block are1. '
              'PE0 starts with PCIN=0. PE1 receives PE0 partial sum after pipeline skew. '
              'Blue horizontal arrows are weight hops; orange vertical arrows are partial sums.')
    text(s, .83, 1.42, 11.7, .43,
         'First block: weight = 1. Each equation is incoming sum + activation × weight.', 22, 'blue', True)
    for x, row, activation, col in ((1.05, 'A', 1, 0), (7.43, 'B', 2, 1)):
        text(s, x, 2.02, 4.60, .42, f'Column {col}: row {row}, activation = {activation}',
             23, 'green', True, center)
        card(s, x, 2.65, 4.60, 1.15, 'PE 0',
             f'0 + ({activation} × 1) = {activation}', 'blue', title_size=21, body_size=30)
        line(s, [(x + 2.3, 3.80), (x + 2.3, 4.66)], 'orange', width=3)
        text(s, x + 2.52, 4.02, 1.96, .45, f'Sum = {activation}', 23, 'orange', True)
        card(s, x, 4.66, 4.60, 1.15, 'PE 1',
             f'{activation} + ({activation} × 1) = {2 * activation}',
             'blue', title_size=21, body_size=30)
    for y in (3.19, 5.20):
        line(s, [(5.65, y), (7.43, y)], 'blue', width=2)
        text(s, 5.78, y - .39, 1.50, .30, 'Weight = 1', 17, 'blue', True, center)
    takeaway(s, 'Follow the orange arrows: the partial sum moves to the next PE; it grows by one product.')

    # Show every addition in one group; avoid unexplained "8 | 16" notation.
    s = stage(3, '3. Continue through all eight PEs in one group',
              'Both columns are shown separately. For group0 of block0, each row-A product is1 '
              'and each row-B product is2. Other groups perform independent copies of this calculation.')
    text(s, .84, 1.43, 11.7, .40, 'Still the first block: every weight is 1.', 24, 'blue', True)
    for x, w, label in ((.9, 1.4, 'PE stage'), (2.65, 4.25, 'Column 0: row A'),
                        (7.55, 4.25, 'Column 1: row B')):
        text(s, x, 2.00, w, .40, label, 23, 'green' if x > 2 else 'ink', True, center)
    for p in range(8):
        y = 2.55 + p * .43
        text(s, .95, y + .025, 1.25, .33, f'PE {p}', 19, 'ink', False, center)
        for x, product in ((2.65, 1), (7.55, 2)):
            rect(s, x, y, 4.25, .36, 'po', 'orange', False)
            text(s, x + .06, y + .005, 4.13, .34,
                 f'{p * product} + {product} = {(p + 1) * product}', 21, 'orange', True, center)
    takeaway(s, 'One group produces 8 for row A and 16 for row B. These are group sums, not final outputs.')

    # Explain the factor of eight explicitly before any temporal accumulation.
    s = stage(4, '4. Combine eight groups to finish the first block',
              'Each independent group covers8 different input positions. '
              'All values within a row and within this block are equal, so the eight group sums are identical. '
              'There is no partial-sum connection between groups; the column ends combine them.')
    text(s, .82, 1.42, 11.7, .42,
         'The 64 input positions are divided into 8 groups of 8 positions.', 24, 'blue', True)
    for g in range(8):
        x = .78 + (g % 4) * 2.30
        y = 2.13 + (g // 4) * 1.58
        card(s, x, y, 2.05, 1.29, f'Group {g}', 'Row A: 8\nRow B: 16',
             'orange', title_size=21, body_size=23)
    card(s, 10.19, 2.35, 2.35, 2.83, 'Column ends',
         'Row A\n8 × 8 = 64\n\nRow B\n8 × 16 = 128', 'green', title_size=21, body_size=25)
    line(s, [(9.73, 3.50), (10.19, 3.50)], 'orange', width=2.5)
    text(s, 1.08, 5.67, 11.1, .43,
         '8 groups × 8 PEs per group × 2 columns = all 128 PEs.', 26, 'blue', True, center)
    takeaway(s, 'First-block contributions: row A = 64; row B = 128. The second block is still to come.')

    s = stage(5, '5. Process the second block: now each weight is 2',
              'The next64 activation values have the same values as the first64. '
              'Row-A PE product=1*2=2; one group=8*2=16; eight groups=128. '
              'Row-B PE product=2*2=4; one group=8*4=32; eight groups=256. '
              'These are new block contributions, not yet the completed accumulated outputs.')
    text(s, .83, 1.42, 11.7, .42,
         'ACT values stay the same: row A uses 1; row B uses 2. Only the weights change.', 22, 'blue', True)
    for x, row, product in ((1.03, 'A', 2), (7.35, 'B', 4)):
        text(s, x, 1.97, 4.70, .4, f'Row {row}', 25, 'green', True, center)
        for y, title, body, color in (
            (2.45, 'One PE product', f'{1 if row == "A" else 2} × 2 = {product}', 'blue'),
            (3.80, 'One group: 8 products', f'8 × {product} = {8 * product}', 'orange'),
            (5.15, 'One column: 8 groups', f'8 × {8 * product} = {64 * product}', 'green'),
        ):
            card(s, x, y, 4.70, 1.10, title, body, color, title_size=22, body_size=25)
            if y < 5:
                line(s, [(x + 2.35, y + 1.10), (x + 2.35, y + 1.35)], 'orange', width=2.5)
    takeaway(s, 'Second-block contributions: row A = 128; row B = 256. Add them to the saved first-block totals.')

    s = stage(6, '6. Keep a running total in each column-end register',
              'Three time snapshots of the same two physical48-bit registers are shown. '
              'First column:0->64->192; second:0->128->384. '
              'Completed integers then pass through the result FIFO and FP32 epilogue; unity scales preserve values.')
    text(s, .82, 1.43, 11.7, .44,
         'Read left → right: these are snapshots of the same two registers at different times.', 22, 'blue', True)
    for x, title in ((2.93, 'Before block 1'), (6.00, 'After block 1'), (9.40, 'After block 2')):
        text(s, x, 2.14, 2.35, .4, title, 22, 'ink', True, center)
    for y, row, states, adds in ((2.96, 'A', [0, 64, 192], [64, 128]),
                                (4.58, 'B', [0, 128, 384], [128, 256])):
        text(s, .82, y + .20, 1.85, .55, f'Row {row}', 28, 'green', True)
        for x, value in zip((2.93, 6.00, 9.40), states):
            rect(s, x, y, 2.35, .87, 'po', 'orange')
            text(s, x + .07, y + .13, 2.21, .58, value, 34, 'orange', True, center)
        for xa, xb, value in ((5.28, 6.00, adds[0]), (8.35, 9.40, adds[1])):
            line(s, [(xa, y + .45), (xb, y + .45)], 'orange', width=2.5)
            text(s, xa - .10, y - .42, xb - xa + .20, .36, f'+{value}', 22, 'orange', True, center)
    text(s, 1.0, 5.91, 11.25, .42,
         'After the last block: outputs 192 and 384 → FP32 epilogue → TMEM.', 24, 'green', True, center)
    takeaway(s, 'Output-stationary here means the running total stays in the column-end register across blocks.')

    s = stage(7, '7. Start the next output with a new weight row',
              'Finish/drain output0, then start output1: column-end accumulators reset for the new dot products. '
              'The ACT rows stay unchanged. Weight row1 contains128 ones, so both block contributions are64/128. '
              'The first output values192/384 have already been produced; new outputs are128/256.')
    card(s, .80, 1.60, 11.70, 1.12, 'Weight row 1: all 128 weights are 1',
         'Reuse the same ACT rows. Reset the running totals for these new outputs.',
         'blue', title_size=25, body_size=22)
    for x, label in ((3.03, 'Reset'), (6.05, '+ first block'), (9.35, '+ second block')):
        text(s, x, 3.05, 2.35, .4, label, 22, 'ink', True, center)
    for y, row, states, increment in ((3.80, 'A', [0, 64, 128], 64),
                                     (5.03, 'B', [0, 128, 256], 128)):
        text(s, .90, y + .10, 1.7, .55, f'Row {row}', 27, 'green', True)
        for x, value in zip((3.03, 6.05, 9.35), states):
            rect(s, x, y, 2.35, .75, 'po', 'orange')
            text(s, x + .06, y + .08, 2.23, .55, value, 32, 'orange', True, center)
        for xa, xb in ((5.38, 6.05), (8.40, 9.35)):
            line(s, [(xa, y + .39), (xb, y + .39)], 'orange', width=2)
            text(s, xa - .10, y - .37, xb - xa + .20, .33,
                 f'+{increment}', 20, 'orange', True, center)
    takeaway(s, 'First weight row gave 192 / 384; second weight row gives 128 / 256. Four outputs are now ready.')

    s = stage(8, '8. Place the four completed results in TMEM',
              'Choose a row-major layout with output row stride2. The two columns of the output matrix '
              'are output channels/weight rows, unlike the two physical PE columns that processed input rows. '
              'Logical storage mapping is shown, not physical write order. Bank=word_address modulo4.')
    text(s, .82, 1.43, 11.7, .43,
         'Each input row has two outputs: one from each weight row.', 24, 'blue', True)
    text(s, 1.80, 2.07, 2.05, .65, 'Output 0\n(weight row 0)', 21, 'blue', True, center)
    text(s, 4.13, 2.07, 2.05, .65, 'Output 1\n(weight row 1)', 21, 'blue', True, center)
    for r, row in enumerate(outputs):
        y = 2.90 + r * 1.42
        text(s, .78, y + .27, .94, .5, 'Row ' + ('A' if r == 0 else 'B'), 21, 'green', True)
        for c, value in enumerate(row):
            x = 1.80 + c * 2.33
            rect(s, x, y, 2.05, 1.12, 'pg', 'green')
            text(s, x + .05, y + .10, 1.95, .56, value, 32, 'green', True, center)
            text(s, x + .05, y + .73, 1.95, .26, f'TMEM word {r * 2 + c}', 15, 'green', False, center)
    line(s, [(6.38, 3.75), (7.06, 3.75)], 'green', width=3)
    for i, value in enumerate(values):
        y = 2.13 + i * .93
        rect(s, 7.20, y, 5.10, .71, 'pg', 'green')
        text(s, 7.37, y + .14, 4.76, .43,
             f'Bank {i}:  word {i}  holds {value}', 24, 'green', True)
    text(s, .98, 5.98, 11.5, .35,
         'Matrix columns = outputs; physical PE columns process input rows A and B.', 20, 'blue', True, center)
    takeaway(s, 'A word address names the stored value. Consecutive words 0, 1, 2, 3 use banks 0, 1, 2, 3.')

    s = stage(9, '9. Read one result and one bias into each VPU lane',
              'Result addresses0..3 and bias16..19 are aligned four-word vectors. '
              'Lane i receives result word i and bias word16+i from bank i. '
              'Read requests/grants and pipeline cycles are omitted; drawing pairs does not promise one-cycle reads. '
              'For this profile result reads use subbank0 and bias reads subbank2 within each bank.')
    text(s, .82, 1.43, 11.7, .43,
         'We now add biases [1, 2, 3, 4] to the four matrix results.', 24, 'blue', True)
    for i, (value, b) in enumerate(zip(values, bias)):
        x = .80 + i * 3.12
        card(s, x, 2.13, 2.64, 1.75, f'TMEM bank {i}',
             f'Word {i}: {value}\nBias word {16 + i}: {b}', 'green', title_size=23, body_size=20)
        line(s, [(x + 1.32, 3.88), (x + 1.32, 4.57)], 'green', width=3)
        card(s, x, 4.57, 2.64, 1.34, f'VPU lane {i}',
             f'Inputs: {value} and {b}', 'blue', title_size=24, body_size=24)
    takeaway(s, 'Each lane gets its own pair of operands. The matrix values and the bias values are separate reads.')

    s = stage(10, '10. All four VPU lanes perform the same ADD',
              'One vector ADD instruction operates independently on four elements. '
              'This is elementwise addition, not a four-lane reduction. '
              'The lane arithmetic has finite pipeline latency; stages shown are logical.')
    text(s, .82, 1.43, 11.7, .43,
         'Each lane adds its two inputs; no value is added to another lane’s value.', 24, 'blue', True)
    for i, (value, b, result) in enumerate(zip(values, bias, added)):
        x = .80 + i * 3.12
        card(s, x, 2.25, 2.64, 1.43, f'VPU lane {i}',
             f'{value} + {b}', 'blue', title_size=24, body_size=32)
        line(s, [(x + 1.32, 3.68), (x + 1.32, 4.50)], 'blue', width=3)
        card(s, x, 4.50, 2.64, 1.26, 'Result', str(result), 'orange', title_size=22, body_size=34)
    takeaway(s, 'One vector operation gives four independent results: 193, 130, 387 and 260.')

    s = stage(11, '11. Write the VPU results back to TMEM',
              'Destination base32 uses bank i at word32+i. '
              'For the current XOR hash, destination words32..35 use subbank1. '
              'Read-result/read-bias/write-output subbanks0/2/1 avoid the illustrated local conflict, '
              'but other units can still arbitrate/replay; no simultaneous single-cycle completion is claimed.')
    text(s, .82, 1.43, 11.7, .43,
         'Use a new output location: words 32, 33, 34 and 35.', 24, 'blue', True)
    for i, result in enumerate(added):
        x = .80 + i * 3.12
        card(s, x, 2.11, 2.64, 1.26, f'VPU lane {i}', str(result),
             'blue', title_size=24, body_size=34)
        line(s, [(x + 1.32, 3.37), (x + 1.32, 4.43)], 'green', width=3)
        card(s, x, 4.43, 2.64, 1.40, f'TMEM bank {i}',
             f'Word {32 + i} = {result}', 'green', title_size=24, body_size=25)
    takeaway(s, 'Read matrix words 0–3 + bias words 16–19 → ADD in four lanes → write output words 32–35.')

    return {
        'stages': 11,
        'M': 2, 'K': 128, 'N': 2,
        'activation_rows': [row_a, row_b],
        'weight_rows': weight_rows,
        'output_matrix': outputs,
        'tmem_result_addresses': list(range(4)),
        'tmem_result_values': values,
        'bias_addresses': list(range(16, 20)),
        'bias_values': bias,
        'vpu_output_addresses': list(range(32, 36)),
        'vpu_output_values': added,
        'first_output_block_contributions': [[64, 128], [128, 256]],
        'first_output_running_totals': [[0, 0], [64, 128], [192, 384]],
        'scale_setup': {'int8_unit': True, 'activation_offset_da': 16,
                        'activation_scale_Sa': 65536, 'weight_scale_Sw': 1,
                        'column_end_group_multiplier': 1, 'epilogue_multiplier': 1},
    }
