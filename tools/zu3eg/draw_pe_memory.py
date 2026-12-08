"""Render the current accelerator's PE/SRAM organization as a paper-style figure.

The logical 64x2 array is folded into eight independent 8x2 cascade groups.
Run: python3 -m tools.zu3eg.draw_pe_memory
"""
import argparse
import json
from pathlib import Path

from .draw_architecture import Figure, export, INK, MUTED, BLUE, GREEN, ORANGE

ROOT = Path(__file__).resolve().parents[2]


def crossing(f, x, y, radius=4):
    f.el('circle', {'cx':x, 'cy':y, 'r':radius, 'fill':'white'})


def memory(f, x, y, w, h, title, body, copies=1):
    for shift in reversed(range(1,copies)):
        f.rect(x+shift*7, y-shift*7, w, h, fill='#eaf3f0', stroke=GREEN, radius=4, sw=1.4)
    f.box(x,y,w,h,title,body,fill='#eaf3f0',color=GREEN,title_size=27,body_size=23)


def pe_group(f, group, x, y):
    """Exactly sixteen cells, two independent vertical chains of eight PEs."""
    f.rect(x,y,245,350,fill='#fcfdff',stroke='#8195ab',radius=7,sw=1.6)
    f.text(x+122.5,y+28,f'Group {group}',size=23,weight=650,anchor='middle',fill=BLUE)
    f.text(x+122.5,y+53,f'Positions i = {8*group}…{8*group+7}',size=19,anchor='middle',fill=MUTED)
    f.rect(x+34,y+66,196,24,fill='#eaf3f0',stroke=GREEN,radius=3,sw=1.2)
    f.text(x+132,y+83,'Activation-lane skew',size=15,anchor='middle',fill=GREEN)
    f.text(x+81,y+107,'j = 0',size=16,anchor='middle',fill=MUTED)
    f.text(x+186,y+107,'j = 1',size=16,anchor='middle',fill=MUTED)
    # Fixed input lanes: each row gets its own decoded weight and activation.
    f.path([(x+22,y),(x+22,y+112+7*26+11)],color=BLUE,arrow=False,width=2)
    f.path([(x+235,y),(x+235,y+66),(x+230,y+66)],color=GREEN,arrow=False,width=2)
    for rail in (128,235):
        f.path([(x+rail,y+90),(x+rail,y+112+7*26-4)],color=GREEN,arrow=False,width=1.7)
    for row in range(8):
        top=y+112+26*row
        f.path([(x+22,top+11),(x+50,top+11)],color=BLUE,width=1.5)
        f.path([(x+112,top+11),(x+155,top+11)],color=BLUE,width=1.5)
        crossing(f,x+128,top+11,3.5)
        f.path([(x+128,top+6),(x+128,top+16)],color=GREEN,arrow=False,width=1.7)
        for col,left,rail in ((0,50,128),(1,155,235)):
            f.path([(x+rail,top-4),(x+left+45,top-4),(x+left+45,top)],
                   color=GREEN,arrow=False,width=1.4)
            if row:
                f.path([(x+left+18,top-4),(x+left+18,top)],color=ORANGE,arrow=False,width=2.2)
            fill='#fff0d9' if (group,row,col)==(0,0,0) else '#e9f0f8'
            stroke=ORANGE if (group,row,col)==(0,0,0) else BLUE
            cell=f.rect(x+left,top,62,22,fill=fill,stroke=stroke,radius=3,sw=1.2)
            f.el('title',text=f'PE[i={8*group+row}, j={col}]: one DSP48E2',parent=cell)
            f.text(x+left+31,top+16,'PE',size=15,weight=600,anchor='middle',fill=BLUE)
            if row<7:
                f.path([(x+left+18,top+22),(x+left+18,top+26)],color=ORANGE,arrow=False,width=2.2)
    for left in (50,155):
        f.path([(x+left+18,y+316),(x+left+18,y+330)],color=ORANGE,arrow=False,width=1.8)
    f.path([(x+68,y+330),(x+173,y+330)],color=ORANGE,arrow=False,width=2)
    f.dot(x+122.5,y+330,color=ORANGE)
    f.path([(x+122.5,y+330),(x+122.5,y+350)],color=ORANGE,arrow=False,width=2)
    f.text(x+195,y+346,'2 × 24 b',size=15,anchor='middle',fill=ORANGE)


def pe_inset(f):
    x,y,w,h=1740,680,510,890
    f.rect(x,y,w,h,fill='#fffdf9',stroke=ORANGE,radius=10,sw=2)
    f.text(x+w/2,y+43,'One PE (DSP48E2)',size=30,weight=650,anchor='middle',fill=ORANGE)
    f.text(x+w/2,y+79,'Repeated 128 times in the MXU',size=23,anchor='middle',fill=MUTED)
    f.box(1770,805,185,88,'Wlo / Whi',['8-bit lanes'],title_size=25,body_size=21)
    f.box(2035,805,185,88,'Activation',['8-bit signed'],fill='#eaf3f0',color=GREEN,title_size=24,body_size=21)
    f.box(1770,935,185,92,'Select + Wreg*',[],title_size=21,body_size=19)
    f.box(2035,935,185,92,'B register',[],fill='#eaf3f0',color=GREEN,title_size=23)
    f.path([(1862,893),(1862,935)],color=BLUE)
    f.path([(2127,893),(2127,935)],color=GREEN)
    f.rect(1910,1070,165,85,fill='#eef3f8',stroke=BLUE)
    f.text(1992.5,1110,'×',size=44,weight=600,anchor='middle',fill=BLUE)
    f.text(1992.5,1139,'8 × 8 product',size=20,anchor='middle')
    f.path([(1862,1027),(1862,1045),(1950,1045),(1950,1070)],color=BLUE)
    f.path([(2127,1027),(2127,1045),(2040,1045),(2040,1070)],color=GREEN)
    f.box(1910,1190,165,72,'M register',[],fill='#fff2df',color=ORANGE,title_size=22)
    f.path([(1992.5,1155),(1992.5,1190)],color=ORANGE)
    f.rect(1910,1305,165,75,fill='#fff2df',stroke=ORANGE)
    f.text(1992.5,1352,'+',size=46,weight=600,anchor='middle',fill=ORANGE)
    f.path([(1992.5,1262),(1992.5,1305)],color=ORANGE)
    f.path([(1770,1343),(1910,1343)],color=ORANGE)
    f.text(1780,1322,'PCIN (48 b)',size=22,fill=ORANGE)
    f.box(1910,1415,165,72,'P register†',[],fill='#fff2df',color=ORANGE,title_size=21)
    f.path([(1992.5,1380),(1992.5,1415)],color=ORANGE)
    f.path([(2075,1451),(2200,1451)],color=ORANGE)
    f.text(2192,1428,'PCOUT',size=20,fill=ORANGE,anchor='end')
    f.text(1760,1516,'* W registers are used in column 1.',size=18,fill=MUTED)
    f.text(1760,1545,'† Chain ends latch P in the column-end unit.',size=18,fill=MUTED)


def build(c):
    f=Figure(2300,2140,'PE array and SRAM organization',
        'openTPU / MYS-ZU3EG K2  •  64 reduction positions × 2 PE columns  •  200 MHz',
        'Paper-style original diagram of the current RTL. All 128 PEs are drawn in a folded view of '
        'eight independent groups, each with two eight-PE reduction chains. Weight lanes move from '
        'column 0 to column 1. Activation SRAM is shared; PEs use DSP pipeline registers, not local SRAM.')
    f.root.set('width','260mm');f.root.set('height',f'{260*f.h/f.w:.3f}mm')
    # Global on-chip tensor SRAM: four banks, each with four sub-banks.
    f.rect(510,170,1130,220,fill='#eaf3f0',stroke=GREEN,radius=9)
    f.text(1075,211,'Global tensor SRAM (TMEM)  ·  256 KiB',size=31,weight=650,fill=GREEN,anchor='middle')
    for bank in range(4):
        bx=532+bank*278
        f.rect(bx,232,260,134,fill='white',stroke=GREEN,radius=5)
        f.text(bx+130,263,f'Bank {bank}  ·  64 KiB',size=24,weight=600,fill=GREEN,anchor='middle')
        for sub in range(4):
            sx=bx+12+sub*60
            f.rect(sx,282,55,52,fill='#f2f7f4',stroke=GREEN,radius=2,sw=1.2)
            f.text(sx+27.5,314,f'S{sub}',size=19,anchor='middle',fill=GREEN)
        f.text(bx+130,352,'4 × 16 KiB hashed sub-banks',size=17,anchor='middle',fill=MUTED)
    f.box(50,170,390,200,'Sequencer + IMEM',
          ['128 KiB instruction SRAM','8-entry dependency window','Unit / loop control'],fill='#f0f3f7',color=MUTED,title_size=29,body_size=24)
    f.box(1740,170,510,220,'VPU / fused DeltaNet',
          ['Four FP32 lanes','Shared vector / reduction arithmetic','DSTEP / STREAM state engine',
           'TMEM access through bank arbitration','Stream delay SRAM / vector buffers'],
          fill='#eaf3f0',color=GREEN,title_size=29,body_size=23)
    f.path([(1640,280),(1740,280)],color=GREEN,both=True,width=3)
    # Read/modify/write return runs outside the array, with no per-PE result SRAM.
    f.path([(1640,1915),(1720,1915),(1720,143),(1110,143),(1110,170)],
           color=GREEN,both=True,width=2.6)
    f.text(1355,132,'FP32 result / accumulator I/O',size=20,fill=GREEN,anchor='middle')
    # TMEM -> quantizer lane, kept outside array cells.
    f.path([(510,310),(475,310),(475,1240),(440,1240)],color=GREEN,width=2.8)
    f.box(50,425,390,120,'Off-chip DDR4  ·  2 GiB',
          ['Weights, state and embeddings'],fill='#f0f3f7',color=MUTED,title_size=27,body_size=23)
    f.box(50,590,390,165,'DMA / two-HP adapter',
          ['HP0 + HP1 to PS DDR','1 KiB scale cache (LUT RAM)',
           'DMA / gather BRAM buffers'],title_size=27,body_size=21)
    f.path([(245,545),(245,590)],both=True,width=2.8)
    memory(f,50,780,390,160,'Weight SRAM / FIFO',
           ['128 × 64 B = 8 KiB','BRAM; row-group replay'])
    memory(f,50,990,390,155,'Scale-metadata SRAM',
           ['128 × (96 + 64) bits','2.5 KiB; BRAM'])
    f.path([(180,755),(180,780)],color=BLUE)
    f.path([(440,660),(455,660),(455,965),(245,965),(245,990)],color=MUTED,width=2.3)
    f.text(403,954,'A',size=22,fill=MUTED)
    # Inputs to the systolic datapath.
    for x in (455,475):crossing(f,x,860)
    f.path([(440,860),(490,860),(490,595),(510,595)],color=BLUE,width=3)
    f.box(510,540,1130,115,'Weight decode and skew registers',
          ['INT4 / INT8 decode → low/high int8 lanes; fixed per-position delays'],title_size=29,body_size=24)
    crossing(f,475,1065)
    f.path([(440,1065),(500,1065),(500,1748),(550,1748)],color=MUTED,width=2.4)
    f.text(520,1640,'Scale metadata',size=21,fill=MUTED)
    f.box(50,1190,390,105,'Activation quantizer',
          ['QACT: FP32 → int8 + scales'],title_size=27,body_size=22)
    memory(f,50,1340,390,300,'ACT SRAM banks',[],copies=2)
    f.text(245,1420,'6 rows × 96 blocks × 64 B',size=24,anchor='middle')
    f.text(245,1454,'36 KiB int8 + 4.5 KiB scales',size=23,anchor='middle')
    for col in range(2):
        bx=70+col*185
        f.rect(bx,1482,165,112,fill='white',stroke=GREEN,radius=5)
        f.text(bx+82.5,1515,f'ACT column {col}',size=21,weight=600,anchor='middle',fill=GREEN)
        f.text(bx+82.5,1548,'Rows '+(', '.join(str(col+2*k) for k in range(3))),size=21,anchor='middle')
        f.text(bx+82.5,1578,'Data + scales',size=19,anchor='middle')
    f.path([(245,1295),(245,1340)],color=GREEN)
    # Array background and operand distribution. This is a logical folded view.
    f.text(1080,704,'128 PEs: 8 groups × (8 cascade stages × 2 columns)',size=29,weight=650,anchor='middle',fill=BLUE)
    f.rect(510,745,1130,900,fill='#f6f8fb',stroke=BLUE,radius=10,sw=2)
    f.text(1075,1629,'Folded view of the logical 64 × 2 array; all 128 PEs shown',size=22,anchor='middle',fill=MUTED)
    # Weight-lane bus: two rows of groups, fixed lanes rather than a packet NoC.
    f.path([(1640,595),(1705,595),(1705,730),(567,730)],color=BLUE,arrow=False,width=3)
    f.path([(1705,730),(1705,1200),(567,1200)],color=BLUE,arrow=False,width=3)
    f.dot(1705,730,color=BLUE)
    # Activation-lane bus from the shared ACT banks to both logical columns.
    f.path([(440,1515),(480,1515),(480,1670),(1670,1670),(1670,773),(780,773)],
           color=GREEN,arrow=False,width=3)
    f.path([(1670,1212),(780,1212)],color=GREEN,arrow=False,width=3)
    for g in range(8):
        gx=545+(g%4)*270;gy=810 if g<4 else 1245
        source_w=730 if g<4 else 1200;source_a=773 if g<4 else 1212
        f.path([(gx+22,source_w),(gx+22,gy)],color=BLUE,arrow=False,width=2)
        f.path([(gx+235,source_a),(gx+235,gy)],color=GREEN,arrow=False,width=2)
        pe_group(f,g,gx,gy)
    # Bundle the sixteen independent group sums; no sum crosses a group boundary.
    for row,cy in ((0,1185),(1,1610)):
        for col in range(4):
            gx=545+col*270;gy=810 if row==0 else 1245
            f.path([(gx+122.5,gy+350),(gx+122.5,cy)],color=ORANGE,arrow=False,width=2)
            f.dot(gx+122.5,cy,color=ORANGE)
        f.path([(667.5,cy),(1625,cy)],color=ORANGE,arrow=False,width=3)
    f.path([(1625,1185),(1625,1660),(1100,1660),(1100,1690)],color=ORANGE,width=3)
    # A line crossing has no junction dot; break the underlying line for clarity.
    crossing(f,1100,1670)
    f.path([(1086,1670),(1114,1670)],color=GREEN,arrow=False,width=3)
    f.box(550,1690,1090,115,'Column ends + deskew / optional PAIR merge',
          ['8 group sums / column → rescale + INT48 accumulate (9 DSPs / column)'],
          fill='#fff2df',color=ORANGE,title_size=28,body_size=24)
    memory(f,550,1860,440,105,'Result SRAM / FIFO × 3',
           ['32 logical rows × 192 bits'],copies=3)
    f.text(770,1997,'0.75 KiB / copy; look-ahead reads',size=22,anchor='middle',fill=MUTED)
    f.path([(770,1805),(770,1860)],color=ORANGE,width=2.8)
    f.box(1050,1860,590,105,'Shared FP32 epilogue  ·  E = 1',
          ['INT48 → FP32; weight / activation scaling'],title_size=27,body_size=23)
    f.path([(990,1915),(1050,1915)],color=ORANGE,width=2.8)
    pe_inset(f)
    f.box(1740,1590,510,380,'Memory and dataflow',
          ['TMEM and operand buffers are shared.',
           'PEs contain pipeline registers.',
           'No per-PE SRAM is instantiated.',
           'Each 8-PE chain starts with PCIN = 0.',
           'Group outputs concatenate into lanes;',
           'chains do not continue between groups.',
           'Capacities denote usable data storage;',
           'BRAM granularity / padding excluded.'],
          fill='white',color=MUTED,title_size=28,body_size=22)
    # Global legend and scope, outside the chip border.
    for x,color,name in ((60,BLUE,'Weights'),(530,GREEN,'Activations / tensor I/O'),(1260,ORANGE,'Partial / accumulated sums')):
        f.path([(x,2070),(x+70,2070)],color=color,width=3)
        f.text(x+88,2078,name,size=24,fill=color)
    f.text(55,2121,'Logical connections, not a placement diagram. Crossings without dots are not junctions. Control wiring is omitted for clarity.',size=23,fill=MUTED)
    return f


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--configuration',type=Path,default=ROOT/'build/zu3eg/address_cache_20261105/hardware/configuration.json')
    parser.add_argument('--out',type=Path,default=ROOT/'docs/img/zu3eg_current')
    args=parser.parse_args();c=json.loads(args.configuration.read_text())
    assert c['arch']['D']==64 and c['arch']['MCOLS']==2 and c['arch']['ACT_ROWS']==6
    assert c['arch']['ACT_BLOCKS']==96
    assert c['rtl_parameters']['FIFO_DEPTH']==128
    assert min(c['rtl_parameters']['MXU_CL'],c['arch']['D']//8)==8
    assert c['arch']['TMEM_WORDS']==65536 and c['arch']['IMEM_WORDS']==32768
    assert c['arch']['LANES']==4 and c['arch']['DSTEP'] and c['arch']['STREAM']
    assert c['rtl_parameters']['MXU_E']==1 and c['rtl_parameters']['TMEM_NSB']==4
    assert c['core_mhz']==200 and c['hp_ports']==[0,1] and c['scale_cache_lines']==32
    args.out.mkdir(parents=True,exist_ok=True)
    path=args.out/'accelerator_pe_sram_architecture.svg';fig=build(c);fig.save(path);export(path,fig,scale=2.5)
    print(path)


if __name__=='__main__':
    main()
