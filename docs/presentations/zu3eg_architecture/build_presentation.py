"""Build the visual, editable PowerPoint for the verified ZU3EG RTL profile.
Run from repository root: .venv/bin/python docs/presentations/zu3eg_architecture/build_presentation.py
"""
import json
import math
from pathlib import Path
from PIL import Image, ImageFont
from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE, MSO_CONNECTOR
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR, MSO_AUTO_SIZE
from pptx.oxml.xmlchemy import OxmlElement
from worked_example_slides import add_worked_example_slides

ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).resolve().parent
ASSETS=OUT/'assets'
DATA=json.loads((OUT/'design_data.json').read_text())
FIG=ROOT/'docs/img/zu3eg_current'
PAPER='https://arxiv.org/html/2412.06464v3'
MODEL='https://huggingface.co/Qwen/Qwen3.5-0.8B'
CONFIG=MODEL+'/raw/main/config.json'
C={'ink':'172536','muted':'536273','blue':'285A86','green':'337361','orange':'A0692C',
   'pale':'F3F6F9','pg':'EAF3F0','pb':'EAF1F8','po':'FFF2DF','line':'CBD4DD','white':'FFFFFF'}
prs=Presentation();prs.slide_width=Inches(13.3333);prs.slide_height=Inches(7.5)
prs.core_properties.title='Qwen3.5-0.8B on ZU3EG: RTL architecture and dataflow'
prs.core_properties.subject='Latest verified 64 x 2 PE accelerator, four VPU lanes, DRAM/AXI and measured performance'
prs.core_properties.author='openTPU architecture study'
prs.core_properties.keywords='ZU3EG;Qwen3.5;DeltaNet;RTL;PE;VPU;AXI;DSP'
slides=[]
FONT_REG='/usr/share/fonts/truetype/croscore/Arimo-Regular.ttf'
FONT_BOLD='/usr/share/fonts/truetype/croscore/Arimo-Bold.ttf'


def measured_lines(value, size, width, bold=False):
    font=ImageFont.truetype(FONT_BOLD if bold else FONT_REG,round(size*8))
    cap=max(1,(width*72-4)*8)
    count=0
    for para in str(value).split('\n'):
        current=''
        for word in para.split():
            candidate=(current+' '+word).strip()
            if current and font.getlength(candidate)>cap:
                count+=1;current=word
            else:current=candidate
        count+=1
    return count


def fitted_size(value, size, width, height, bold=False):
    size=float(size)
    while size>9 and measured_lines(value,size,width,bold)*size*1.12>max(1,height*72-2):
        size-=.5
    return size



def rgb(c):return RGBColor.from_string(C.get(c,c))
def text(s,x,y,w,h,value,size=20,color='ink',bold=False,align=None):
    box=s.shapes.add_textbox(Inches(x),Inches(y),Inches(w),Inches(h))
    tf=box.text_frame;tf.clear();tf.word_wrap=True;tf.auto_size=MSO_AUTO_SIZE.NONE
    size=fitted_size(value,size,w,h,bold)
    tf.margin_left=Inches(.025);tf.margin_right=Inches(.025);tf.margin_top=Inches(.015);tf.margin_bottom=0
    for i,line in enumerate(str(value).split('\n')):
        p=tf.paragraphs[0] if i==0 else tf.add_paragraph();p.text=line
        p.font.name='Arial';p.font.size=Pt(size);p.font.bold=bold;p.font.color.rgb=rgb(color)
        p.space_after=Pt(0);p.line_spacing=1.05
        if align is not None:p.alignment=align
    return box

def rect(s,x,y,w,h,fill='pale',line='line',radius=True):
    r=s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE if radius else MSO_SHAPE.RECTANGLE,
                          Inches(x),Inches(y),Inches(w),Inches(h))
    r.fill.solid();r.fill.fore_color.rgb=rgb(fill)
    r.line.color.rgb=rgb(line);r.line.width=Pt(.9)
    r._element.spPr.append(OxmlElement('a:effectLst'))
    if radius:r.adjustments[0]=.1
    return r

def card(s,x,y,w,h,title,body='',color='blue',fill=None,title_size=22,body_size=19):
    r=rect(s,x,y,w,h,fill or {'blue':'pb','green':'pg','orange':'po'}.get(color,'pale'),color)
    while title_size>15 and measured_lines(title,title_size,w-.26,True)>1:
        title_size-=.5
    title_h=title_size*1.2/72+.04
    text(s,x+.13,y+.10,w-.26,title_h,title,title_size,color,True)
    if body:
        body_y=.10+title_h+.05
        text(s,x+.13,y+body_y,w-.26,h-body_y-.09,body,body_size)
    return r

def line(s,points,color='blue',arrow=True,dashed=False,width=2):
    for i,(a,b) in enumerate(zip(points,points[1:])):
        sh=s.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(a[0]),Inches(a[1]),Inches(b[0]),Inches(b[1]))
        sh.line.color.rgb=rgb(color);sh.line.width=Pt(width)
        ln=sh._element.spPr.get_or_add_ln()
        if dashed:
            d=OxmlElement('a:prstDash');d.set('val','dash');ln.append(d)
        if arrow and i==len(points)-2:
            t=OxmlElement('a:tailEnd');t.set('type','triangle');t.set('w','sm');t.set('len','sm');ln.append(t)

def dot(s,x,y,color='blue',d=.07):
    sh=s.shapes.add_shape(MSO_SHAPE.OVAL, Inches(x-d/2),Inches(y-d/2),Inches(d),Inches(d))
    sh.fill.solid();sh.fill.fore_color.rgb=rgb(color);sh.line.fill.background()

def picture(s,path,x,y,w,h,crop=None):
    im=Image.open(path);iw,ih=im.size
    if crop:
        l,t,r,b=crop
        target=(r-l)*iw/((b-t)*ih)
    else:target=iw/ih
    dw=min(w,h*target);dh=dw/target
    sh=s.shapes.add_picture(str(path),Inches(x+(w-dw)/2),Inches(y+(h-dh)/2),width=Inches(dw),height=Inches(dh))
    if crop:
        sh.crop_left=l;sh.crop_top=t;sh.crop_right=1-r;sh.crop_bottom=1-b
    return sh

def notes(s,body):s.notes_slide.notes_text_frame.text=body

def base(title,chapter,source='RTL + latest verified profile',note=''):
    s=prs.slides.add_slide(prs.slide_layouts[6]);slides.append(s)
    s.background.fill.solid();s.background.fill.fore_color.rgb=rgb('white')
    rect(s,.37,.39,.08,.66,'green','green',False)
    text(s,.57,.20,11.9,.25,chapter.upper(),10,'green',True)
    text(s,.56,.53,12.1,.65,title,30,'ink',True)
    line(s,[(.57,1.18),(12.78,1.18)],'line',False,width=.7)
    text(s,.57,7.12,11.5,.23,source,10,'muted')
    text(s,12.30,7.09,.5,.28,f'{len(slides):02d}',11,'muted',align=PP_ALIGN.RIGHT)
    notes(s,note or source)
    return s

def takeaway(s,value,color='green'):
    rect(s,.59,6.52,12.15,.45,'pg' if color=='green' else 'pb',color)
    text(s,.75,6.58,11.8,.30,value,17,color,True)

def step(s,num,title,body,x,y,w=2.75,h=1.35,color='blue'):
    card(s,x,y,w,h,f'{num}  {title}',body,color,title_size=21,body_size=19)

def metric(s,x,y,w,value,label,color='blue'):
    rect(s,x,y,w,1.05,'pale','line')
    text(s,x+.12,y+.10,w-.24,.45,value,29,color,True)
    text(s,x+.12,y+.65,w-.24,.3,label,14,'muted')

def matrix(s,x,y,values,label,color='green',cw=.9,ch=.55):
    text(s,x,y-.43,max(cw*len(values[0]),2),.35,label,19,color,True)
    for r,row in enumerate(values):
        for c,v in enumerate(row):
            rect(s,x+c*cw,y+r*ch,cw-.05,ch-.05,'pg' if color=='green' else 'pb',color)
            text(s,x+c*cw,y+r*ch+.08,cw-.05,ch-.1,v,20,color,True,PP_ALIGN.CENTER)

def source_link(s,label,url):
    for sh in list(s.shapes):
        if sh.has_text_frame and sh.top > Inches(7.0) and sh.left < Inches(12):
            el=sh._element;el.getparent().remove(el)
    b=text(s,.60,7.10,11.5,.26,label,10,'muted')
    b.text_frame.paragraphs[0].runs[0].hyperlink.address=url


# 01 -----------------------------------------------------------------
s=base('Qwen3.5-0.8B: text decoder on ZU3EG','Architecture and dataflow',
       'Verified profile: mys-zu3eg:d64-m2-r6-cl2-fused | Presentation: 9 November 2026',
       'This presentation documents the latest source-matched routed bitstream and three board runs from 5 November 2026. '
       'Text-only inference: INT4 transformer weights, INT8 vocabulary head, FP32 state/vector arithmetic. '
       'Sources: build/zu3eg/address_cache_20261105/hardware/configuration.json and repeat_summary.json. '
       'Diagrams from docs/img/zu3eg_current are reused throughout; worked examples are explanatory, not cycle-accurate traces.')
picture(s,FIG/'accelerator_pe_sram_architecture.png',.60,1.40,6.2,5.40)
text(s,7.15,1.65,5.35,1.1,'From the model\nto one processing element',31,'blue',True)
for y,n,t in ((3.13,'01','Model and DeltaNet'),(3.94,'02','DRAM, SRAM and VPU lanes'),(4.75,'03','128 PEs and a worked example'),(5.56,'04','DSPs and measured performance')):
    text(s,7.15,y,.55,.4,n,20,'green',True);text(s,7.85,y,4.65,.45,t,21)

# 02 -----------------------------------------------------------------
s=base('Text-only Qwen: a 24-layer hybrid decoder','Model', 'Source: local checkpoint config; official Qwen configuration [S2]',
       'Dimensions verified against models/Qwen3.5-0.8B/config.json and safetensors tensor headers. '
       'The language decoder has 24 layers, H=1024, FFN=3584, vocabulary=248320. Eighteen Gated DeltaNet layers and six full/gated-attention layers. '
       'The hardware deployment is text-only; the vision encoder and optional MTP are outside this benchmark. Official source: '+CONFIG)
for x,v,l in ((.60,'0.8B','Model family'),(3.73,'24','Decoder layers'),(6.86,'1024','Hidden width'),(9.99,'248,320','Vocabulary')):metric(s,x,1.45,2.75,v,l)
for x,label,color in ((.9,'Gated DeltaNet','green'),(3.72,'Gated DeltaNet','green'),(6.54,'Gated DeltaNet','green'),(9.36,'Gated attention','blue')):
    card(s,x,3.20,2.65,1.15,label,'+ FFN',color,title_size=20,body_size=18)
    if x<9:line(s,[(x+2.65,3.77),(x+2.82,3.77)],color)
text(s,.92,2.70,10.9,.35,'One four-layer pattern',21,'muted')
text(s,5.40,4.66,2.4,.6,'Repeat × 6',30,'blue',True)
text(s,1.0,5.30,11.7,.40,'INT4 body + INT8 head • FP32 state/vector arithmetic • FFN width 3584',21)
text(s,1.0,5.91,11.7,.35,'≈ 1.55 GOP per decode token at short context (1 MAC = 2 operations)',20,'blue',True)
takeaway(s,'Different layer types explain why the design needs both an integer MXU and a FP32 VPU.')

# 03 -----------------------------------------------------------------
s=base('DeltaNet: a compact memory inside the model','DeltaNet',
       'Yang, Kautz & Hatamizadeh, ICLR 2025, Fig. 1 right panel (cropped), CC BY 4.0 [S1]',
       'The image is a crop of Figure 1 from Gated Delta Networks: Improving Mamba2 with Delta Rule, arXiv:2412.06464v3, ICLR 2025. '
       'Attribution: Songlin Yang, Jan Kautz, Ali Hatamizadeh. License CC BY 4.0. Only the generic block-design panel is used; '
       'the paper hybrid schedules are not claimed to be Qwen schedules. License: https://creativecommons.org/licenses/by/4.0/ . Source: '+PAPER)
picture(s,ASSETS/'deltanet_paper_block.png',.70,1.45,5.3,4.9)
card(s,6.45,1.65,5.6,1.15,'Key / value','Identify the association to store.','blue')
card(s,6.45,3.03,5.6,1.15,'Delta update','Correct the state’s current prediction.','orange')
card(s,6.45,4.41,5.6,1.15,'Gate + query','Retain useful memory, then read an output.','green')
takeaway(s,'A fixed-size recurrent state summarizes history in each DeltaNet layer.')
source_link(s,'Paper figure: Yang et al., ICLR 2025, Fig. 1 (cropped); CC BY 4.0',PAPER)

# 04 -----------------------------------------------------------------
s=base('One Gated DeltaNet update, in four steps','DeltaNet', 'Simplified recurrence [S1]; mapped to current RTL [S4]',
       'The per-head core update is Sbar=g*Sprev; delta=beta*(v-Sbar*k); S=Sbar+delta*k^T; o=S*q. '
       'The RTL uses the mathematically equivalent g*(Sprev*k) form with the ISA-defined FP32 rounding sequence. '
       'The state is fixed-size per DeltaNet head; Qwen still has separate full-attention KV caches. Source: '+PAPER)
for i,(title,body,col) in enumerate((('Retain','Scale old state by g','green'),('Predict','Read memory with k','blue'),('Correct','Write β × prediction error','orange'),('Read','Query updated state with q','green'))):
    step(s,i+1,title,body,.7+3.14*i,2.15,2.75,1.65,col)
    if i<3:line(s,[(3.45+3.14*i,2.98),(3.84+3.14*i,2.98)],col)
card(s,1.0,4.45,5.2,1.2,'State per head','128 × 128 FP32 = 64 KiB','green',body_size=23)
card(s,6.85,4.45,5.2,1.2,'Model-level distinction','Full-attention layers retain their KV cache.','blue',body_size=20)
takeaway(s,'The learned model weights are used for projections; DeltaNet updates recurrent state.')

# 05 -----------------------------------------------------------------
s=base('Published model scores give task-level context','Model benchmarks',
       'Official Qwen3.5-0.8B model card, non-thinking mode; accessed 9 Nov 2026 [S3]',
       'Selected official non-thinking model-card scores, reported as 0–100: MMLU-Pro 29.7, MMLU-Redux 48.5, C-Eval 46.4, IFEval 52.1. '
       'These are upstream model results, not measurements of the current INT4 body / INT8 head deployment. '
       'The on-board validation checks bit-identity against the quantized ISA reference; it does not re-run these public task benchmarks. '+MODEL)
for i,(label,val) in enumerate(DATA['public_benchmarks'].items()):
    y=1.8+i*.95;text(s,.82,y,2.5,.42,label,22)
    rect(s,3.65,y+.05,7.45,.30,'pale','pale',False)
    rect(s,3.65,y+.05,7.45*val/100,.30,'blue','blue',False)
    text(s,11.37,y-.02,1,.48,f'{val:.1f}',25,'blue',True)
text(s,3.64,5.77,8.2,.3,'0                                              Score (0–100)                                             100',12,'muted')
takeaway(s,'Board correctness is ISA bit-exactness; public task accuracy was not re-evaluated at INT4.')
source_link(s,'Official model-card results — non-thinking mode (upstream model)',MODEL)

# 06 -----------------------------------------------------------------
s=base('Two independent AXI paths feed one shared DDR','System', 'Source: boards/mys-zu3eg/build.tcl; existing DRAM/AXI figure [S4]',
       'Reuse of the existing dram_axi_connections.png with a crop of one path. Both paths have their own asynchronous 256-bit clock converter, '
       'then 256-to-128 downsizer in the 332.8125 MHz domain, then PS HP0/HP1. HP2 and HP3 are disabled. '
       'The DDR physical clock is not the HP AXI clock. DMA/stores use HP0; A scales and scalar QST stores use HP1. '
       'Weights are adaptively assigned in 512-byte regions, with ordered returns and existing fences. Ethernet carries model/IO; JTAG programs PL.')
for x,w,t,b,col in ((.6,2.6,'Memory adapter','200 MHz\n256-bit masters','blue'),(3.7,2.3,'AXI CDC × 2','Independent\nclock crossings','blue'),(6.5,2.8,'Downsize × 2','256 → 128 bit\n332.8125 MHz','green'),(9.8,2.9,'HP0 + HP1','Shared PS DDR\n2 GiB DDR4','green')):
    card(s,x,1.65,w,1.65,t,b,col,title_size=22,body_size=21)
    if x<9:line(s,[(x+w,2.49),(x+w+.48,2.49)],col)
picture(s,FIG/'dram_axi_connections.png',.68,3.58,11.95,1.75,crop=(.25,.34,.70,.46))
text(s,.85,5.49,11.6,.64,'Weights use both paths; DMA uses HP0; scales / scalar stores use HP1.\nPrepared DDR image: 1.49 GiB, including the FP32 embedding table.',20)
takeaway(s,'Clock crossing stays wide; width conversion happens at the faster HP clock.')

# 07 -----------------------------------------------------------------
s=base('Inside the accelerator: three cooperating datapaths','Core', 'Existing accelerator_architecture.png; current RTL/profile [S4]',
       'Original core figure reused. TMEM is shared by DMA, VPU, quantizer and MXU epilogue. The MXU performs integer matrix projections; '
       'the VPU handles FP32 vector/composite/reduction work; the DMA moves tensors and DeltaNet state. '
       'Sequencer dispatch is dependency checked. This profile has one slice, D64 MCOLS2, ACT_ROWS6, four VPU lanes and fused streams.')
picture(s,FIG/'accelerator_architecture.png',.55,1.40,6.50,5.5)
card(s,7.35,1.65,5.15,1.2,'MXU — integer projections','128 PEs consume streamed weights and ACT rows.','blue')
card(s,7.35,3.15,5.15,1.2,'VPU — vector / recurrent work','Four FP32 lanes share reduction and stream arithmetic.','green')
card(s,7.35,4.65,5.15,1.2,'DMA — data movement','Connect DRAM state, operand buffers and TMEM.','orange')

# 08 -----------------------------------------------------------------
s=base('SRAM reuse keeps operands close to computation','Memory hierarchy', 'Logical capacities from RTL parameters; BRAM padding excluded [S4]',
       'TMEM:65536*32 bits=256KiB, single copy, 4 banks each 4 sub-banks. '
       'ACT logical payload:6*96*64 bytes=36KiB, plus6*96*8 bytes=4.5KiB scale records; group address/BRAM padding excluded. '
       'Weight FIFO:128*64B=8KiB. Scale FIFOs:128*(96+64)bits=2.5KiB. '
       'Result FIFO:32*(2*48+2*32+32)bits=768 bytes per look-ahead copy, three copies. IMEM:32768*32 bits=128KiB. '
       'PEs contain DSP pipeline registers; no per-PE SRAM is present.')
card(s,.7,1.55,11.95,1.05,'TMEM: 256 KiB shared scratchpad','Four banks; four hashed sub-banks per bank.','green',body_size=20)
for x,t,b,col in ((.75,'ACT SRAM','6 activation rows\n36 KiB + scale records','green'),(4.98,'Weight FIFO','128 × 64 B = 8 KiB\nReplay streamed weights','blue'),(9.20,'Scale FIFO','2.5 KiB logical\nBlock metadata / scales','green')):
    card(s,x,3.18,3.4,1.55,t,b,col,title_size=24,body_size=20)
    line(s,[(x+1.7,2.60),(x+1.7,3.18)],col)
text(s,.92,5.35,11.7,.64,'IMEM holds the program. Result SRAM buffers completed rows before FP32 writeback.',22)
takeaway(s,'The SRAMs are shared buffers; the PEs themselves use registers, not local SRAMs.')

# 09 -----------------------------------------------------------------
s=base('Four VPU lanes process four FP32 elements per issue','VPU', 'Source: otpu_vpu.sv, otpu_tmem.sv and otpu_slice.sv [S4]',
       'The current HAS_SE=1, LANES=4 design shares slot-0, U and Q arithmetic with composite functions. '
       'Simple compatible vector operations can issue four elements together. This is an issue-width statement, not a one-cycle total-latency claim. '
       'Nonlinear functions use multiple passes; reductions fold lane partials through the shared tree. '
       'TMEM is banked by logical word address modulo4; barrel-rotator routing preserves lane ordering for unaligned starts.')
for i in range(4):
    x=.85+i*3.12
    card(s,x,1.65,2.65,1.35,f'Bank {i}','4 × 16 KiB sub-banks', 'green',title_size=24,body_size=17)
    for sb in range(4):rect(s,x+.22+sb*.56,2.76,.47,.13,'pg','green',False)
    line(s,[(x+1.325,3.0),(x+1.325,3.50)],'green')
    card(s,x,3.50,2.65,1.40,f'Lane {i}','FP32 arithmetic\noperand A + operand B','blue',title_size=25,body_size=20)
    line(s,[(x+1.325,4.90),(x+1.325,5.30)],'green')
    rect(s,x,5.30,2.65,.6,'pg','green');text(s,x+.05,5.45,2.55,.35,'FP32 result',21,'green',True,PP_ALIGN.CENTER)
takeaway(s,'Pipeline latency is several clocks; nonlinear functions and reductions need additional work.')

# Shared reduction view ------------------------------------------------
s=base('VPU reductions combine values through one shared tree','VPU reductions',
       'Conceptual RSUM example; 64-partial reduction in otpu_vpu.sv [S4]',
       'For the illustrative SUM of128 ones, the64 interleaved accumulators each receive two1 terms. '
       'With4 physical lanes, each lane carries16 accumulator slots. The shared folding tree reduces the64 partials to128. '
       'This is an arithmetic illustration, not a cycle-accurate schedule. Fixed fill/drain, tree latency and TMEM arbitration are omitted. '
       'DeltaNet dots A and Q share the same reduction tree in separate scheduled windows.')
text(s,.90,1.48,11.5,.5,'Example: SUM of 128 values, all equal to 1',25,'blue',True)
for i in range(4):
    x=.85+i*3.12
    card(s,x,2.25,2.65,1.35,f'Lane {i}','16 partial sums\neach equal to 2','green',title_size=24,body_size=20)
    line(s,[(x+1.325,3.60),(4.90+i*1.15,4.50)],'green')
card(s,4.20,4.50,4.90,1.1,'Shared folding tree','64 partials → SUM = 128','orange',title_size=25,body_size=22)
text(s,1.0,5.96,11.5,.35,'Elementwise operations keep four outputs; reductions combine the vector into a row result.',19,'muted')
takeaway(s,'Four lanes handle vector math; one shared folding tree handles reductions.')

# 10 -----------------------------------------------------------------
s=base('A lane is routed to a bank — it is not permanently tied','VPU and banks',
       'Bank = word address mod 4; conflict/replay behavior from TMEM_IMPL=3 [S4]',
       'For a contiguous read starting at word3, logical lanes0..3 request addresses3,4,5,6, which map to banks3,0,1,2. '
       'The rotator returns values to the original logical lane order. Four hashed sub-banks per bank provide additional independent storage ports. '
       'Read contenders may be replayed; the sub-banks are not sixteen VPU lanes. No 2x memory pumping is used (TMEM_PMP=0).')
text(s,.9,1.55,11.9,.46,'Example: an unaligned four-word vector starts at address 3',24,'blue',True)
bank_colors=['green','blue','orange','muted']
for bank in range(4):
    x=.9+bank*3.08
    card(s,x,2.45,2.5,1.0,f'Bank {bank}',f'Address {4+bank if bank<3 else 3}',bank_colors[bank],title_size=25,body_size=20)
for lane,bank in enumerate((3,0,1,2)):
    x=.9+lane*3.08
    rect(s,x,4.85,2.5,.78,'pale',bank_colors[bank])
    text(s,x+.07,5.02,2.36,.4,f'Lane {lane}: word {3+lane}',21,bank_colors[bank],True,PP_ALIGN.CENTER)
    line(s,[(.9+bank*3.08+1.25,3.45),(x+1.25,4.85)],bank_colors[bank],width=2)
text(s,1.0,5.92,11.7,.4,'Conflicting requests are arbitrated or replayed; returned element order is preserved.',21)

# 11 -----------------------------------------------------------------
s=base('The 128 PEs form eight independent reduction groups','PE array',
       'Existing PE/SRAM figure, folded logical view; otpu_mxu.sv [S4]',
       'D64 and MCOLS2 give128 PE instances, one DSP48E2 each. Effective chain length CLS=min(MXU_CL16,D/8)=8. '
       'The 64 reduction positions are grouped into8 chains per column. The image folds groups into two display rows; '
       'it is not a physical placement or a general packet NoC. Weight lanes move column0 to1; partial sums stay within each8-PE chain.')
picture(s,FIG/'accelerator_pe_sram_architecture.png',.62,1.45,7.3,5.2,crop=(.22,.31,.715,.77))
metric(s,8.35,1.70,3.8,'8 × 8 × 2 = 128','Groups × chain stages × columns')
card(s,8.35,3.05,3.8,1.20,'Horizontal: weights','Column 0 → column 1 register hops.','blue',title_size=21,body_size=19)
card(s,8.35,4.55,3.8,1.20,'Vertical: partial sums','Each chain reduces eight products.','orange',title_size=21,body_size=19)

# 12 -----------------------------------------------------------------
s=base('One PE multiplies; its column end completes the reduction','PE',
       'Existing PE inset + otpu_tech_dsp.sv / otpu_mxu.sv [S4]',
       'A PE uses one DSP48E2 configured for int8 operand products: activation B register, optional column1 weight registers, M product register, '
       'and P cascade addition. At FIRST, PCIN=0. Chain-end P register is bypassed into column-end input registers. '
       'Each column end uses9 DSP48E2s for8 group rescale terms and48-bit accumulation. The FP32 epilogue is shared E=1.')
picture(s,FIG/'accelerator_pe_sram_architecture.png',.8,1.6,5.1,4.8,crop=(.758,.495,.976,.702))
card(s,6.4,1.65,5.6,1.15,'PE: one DSP48E2','product + incoming partial sum','blue',body_size=22)
card(s,6.4,3.15,5.6,1.15,'Eight PEs → one group sum','Independent chains; no carry between groups.','orange')
card(s,6.4,4.65,5.6,1.15,'Eight groups → one column result','Rescale / accumulate, then shared FP32 epilogue.','green')

# Dataflow -----------------------------------------------------------------
s=base('What stays, and what moves, during an MXU operation?','MXU dataflow',
       'Source: ACT RAM, MXU and DSP RTL; stationary terminology: Eyeriss, ISCA 2016',
       'This is a hierarchical hybrid, not a conventional PE-level weight-stationary array. '
       'Activations remain in ACT SRAM for reuse across output weight rows; their blocks are read and skewed into changing PE input registers. '
       'Weights stream from DDR through the FIFO, are skewed by chain position, and hop from column0 to column1. '
       'Each column contains8 independent8-PE chains; partial sums flow only within a chain. '
       'The drawing expands one group, not all128 PEs. Each column end combines8 rescaled group sums and retains its48-bit output accumulator across K blocks. '
       'FIFO replay is weight reuse at the buffer level, not retention of a weight inside a PE. '
       'For the usual prefill mapping, the two columns process two activation rows; decode INT4 PAIR instead splits K blocks. '
       'This slide classifies the MXU, not the separate VPU/TMEM stream datapath. '
       'RTL: rtl/mem/otpu_actram.sv:1; rtl/mxu/otpu_mxu.sv:1,760; rtl/tech/xilinxus/otpu_tech_dsp.sv:8,65. '
       'Stationary definitions: https://eems.mit.edu/wp-content/uploads/2016/04/eyeriss_isca_2016.pdf . '
       'The schematic omits register skew and cycle latency.')
card(s,.72,2.28,2.66,2.48,'ACT SRAM','Activation rows\nremain here.\n\nRead a new block\ninto the PEs.','green',title_size=24,body_size=22)
text(s,.85,5.00,2.42,.72,'Reused for successive\noutput weight rows',18,'green',True,PP_ALIGN.CENTER)
line(s,[(3.38,3.50),(4.12,3.50)],'green',width=3)
text(s,3.44,2.95,.65,.48,'Read',15,'green',True,PP_ALIGN.CENTER)

rect(s,4.18,1.58,4.03,3.65,'pale','line')
text(s,4.34,1.72,3.68,.35,'ONE of eight parallel groups',18,'ink',True,PP_ALIGN.CENTER)
text(s,4.43,2.17,1.28,.30,'Column 0',16,'blue',True,PP_ALIGN.CENTER)
text(s,6.65,2.17,1.28,.30,'Column 1',16,'blue',True,PP_ALIGN.CENTER)
for p in range(8):
    y=2.72+p*.28
    for x in (4.65,6.87):
        rect(s,x,y,.86,.20,'pb','blue',False)
        text(s,x+.01,y-.006,.84,.21,f'PE {p}',11,'blue',True,PP_ALIGN.CENTER)
        if p<7:line(s,[(x+.43,y+.20),(x+.43,y+.28)],'orange',width=1.5)
    line(s,[(5.51,y+.10),(6.87,y+.10)],'blue',width=1.5)
text(s,5.61,2.35,1.18,.30,'Weights →',14,'blue',True,PP_ALIGN.CENTER)
text(s,4.38,5.32,3.73,.32,'8 group sums per column',17,'orange',True,PP_ALIGN.CENTER)
for x,tag in ((4.52,'CE₀'),(6.66,'CE₁')):
    line(s,[(x+.60,5.66),(x+.60,5.81)],'orange',width=2)
    rect(s,x,5.81,1.24,.43,'po','orange')
    text(s,x+.02,5.87,1.20,.27,tag+' reg',16,'orange',True,PP_ALIGN.CENTER)

for y,title,body,col in (
    (1.55,'HOLD activations','Input-stationary in SRAM; PE inputs change.','green'),
    (2.73,'STREAM weights','Not weight-stationary in PEs. FIFO replay reuses weights.','blue'),
    (3.91,'MOVE partial sums','Each 8-PE chain passes sums onward.','orange'),
    (5.09,'HOLD running outputs','Output-stationary at column-end 48-bit registers.','orange'),
):
    card(s,8.65,y,3.96,1.02,title,body,col,title_size=20,body_size=17)
takeaway(s,'Hybrid: ACT stationary in SRAM; weights stream; outputs stationary at column ends.')
source_link(s,'RTL: ACT RAM / MXU / DSP; terminology: Eyeriss, ISCA 2016 (linked)',
            'https://eems.mit.edu/wp-content/uploads/2016/04/eyeriss_isca_2016.pdf')

# Continuous worked example -----------------------------------------------
example_start = len(slides) + 1
example_data = add_worked_example_slides(
    base=base, card=card, text=text, rect=rect, line=line,
    takeaway=takeaway, center=PP_ALIGN.CENTER)
example_data['slide_numbers'] = list(range(example_start, len(slides) + 1))
(OUT / 'worked_example.json').write_text(json.dumps(example_data, indent=2) + '\n')

# 13 -----------------------------------------------------------------
s=base('Prefill reuses rows; decode uses INT4 column pairing','Reuse modes', 'Source: MXU replay / PAIR rules; current ACT_ROWS=6 [S4]',
       'Columns represent stationary activation rows, not different output weight rows. For prefill M4, two groups of2 activation rows replay the same weight row from the FIFO. '
       'Capacity6 supports three row groups. For decode M1, INT4 PAIR assigns the low/high K blocks to the two columns and merges their integer results. '
       'INT8 M1 vocabulary-head work uses one active column. These occupancy facts are used in the ideal-ceiling calculation.')
card(s,.75,1.6,5.65,4.45,'Prefill: multiple prompt rows','One streamed weight row serves several activation rows.','green',title_size=27,body_size=22)
for i in range(4):
    rect(s,1.05,3.07+i*.49,1.7,.38,'pg','green');text(s,1.13,3.10+i*.49,1.55,.3,f'ACT row {i}',17)
for yy,tag in ((3.10,'Group 0: rows 0 / 1'),(4.20,'Group 1: rows 2 / 3')):
    card(s,3.2,yy,2.8,.9,tag,'Same two PE columns','blue',title_size=16,body_size=16)
    line(s,[(2.75,yy+.35),(3.2,yy+.35)],'green')
card(s,6.9,1.6,5.65,4.45,'Decode: one token','INT4 PAIR splits K work across both columns.','blue',title_size=27,body_size=22)
card(s,7.2,3.20,2.25,1.15,'Column 0','Low K block','blue',title_size=21)
card(s,9.85,3.20,2.25,1.15,'Column 1','High K block','blue',title_size=21)
line(s,[(8.33,4.35),(8.33,4.75),(10.95,4.75),(10.95,4.35)],'orange',False)
text(s,8.25,5.07,3.6,.4,'PAIR merge → one token result',19,'orange',True,PP_ALIGN.CENTER)
takeaway(s,'FIFO replay reuses weights across prompt rows; INT4 decode PAIR uses both columns for one row.')


# 17 -----------------------------------------------------------------
s=base('Fused DeltaNet joins the DMA stream and shared VPU','Stream engine',
       'Source: otpu_dma.sv, otpu_vpu.sv and otpu_se_tail.sv [S4]',
       'The DMA fills q,k,v and gate vectors, reads FP32 state through logicalB, and streams4 FP32 words per enabled beat. '
       'Shared VPU dot-A reduction predicts a row; scalarD computes the correction; U performs state decay/update; Q reads the updated state. '
       'The DMA gathers new state to DDR and outputs to TMEM. Stage units are shared with VOP/composite operations, so simultaneous peak rates cannot be added. '
       'Four-lane DSTEP supports128x128 heads; its state delay is137 enabled cycles and delay RAM has256 entries.')
card(s,.7,1.65,3.0,1.3,'DMA state stream','DDR → 4 FP32 words','blue',title_size=24,body_size=21)
card(s,4.35,1.65,3.0,1.3,'Shared VPU','Dot / correction / update','green',title_size=24,body_size=20)
card(s,8.0,1.65,4.0,1.3,'DMA gather / writeback','Updated state → DDR\nReadout → TMEM','blue',title_size=24,body_size=20)
line(s,[(3.7,2.3),(4.35,2.3)],'green');line(s,[(7.35,2.3),(8.0,2.3)],'green')
for i,(t,b) in enumerate((('Dot A','S × k'),('Delta','β(v − gSk)'),('Update','gS + delta × kᵀ'),('Dot Q','Snew × q'))):
    card(s,.8+i*3.12,4.15,2.7,1.35,t,b,'orange' if i in (1,2) else 'green',title_size=24,body_size=22)
    if i<3:line(s,[(3.5+i*3.12,4.83),(3.92+i*3.12,4.83)],'orange')
text(s,.95,5.96,11.6,.35,'Greedy decode: VPU ARGMAX → RLD / LOOP → DDR embedding fetch → next token',18,'blue',True)
takeaway(s,'Fusion removes intermediate TMEM steps; state traffic and arithmetic still take time.')

# 18 -----------------------------------------------------------------
s=base('252 DSPs: 128 PEs plus supporting arithmetic','DSP accounting',
       'Exact DSP48E2 cell count from latest routed checkpoint; 252 / 360 = 70% [S5]',
       'Read-only Vivado hierarchy query on build/zu3eg/address_cache_20261105/hardware/project/opentpu_zu3eg.runs/impl_1/system_wrapper_routed.dcp. '
       'Exact counts: PE128; column ends18 (2*9); MXU other8=FP32 scaling/RMW6 +address/math2; VPU46; quantizer40; sequencer7; DMA2;RLD/register math3. '
       'VPU46=slot0 lanes16 +U stages16 +Q stages8 +shared scalarD6; these overlap/shared functions and do not represent46 independent generic MACs. '
       'DSPs are actual cells, not logical multiplier estimates. Memory bridge/cache0DSP.')
labels=[('PE array',128),('MXU column ends',18),('MXU epilogue / address',8),('VPU / stream engine',46),('Quantizer',40),('Sequencer',7),('DMA address math',2),('RLD / register math',3)]
for i,(label,n) in enumerate(labels):
    y=1.47+i*.54;text(s,.80,y,4.2,.35,label,19)
    rect(s,5.15,y+.05,4.7*n/128,.22,'green' if label.startswith('VPU') else 'blue','green' if label.startswith('VPU') else 'blue',False)
    text(s,10.20,y-.03,.75,.38,str(n),22,'blue',True)
metric(s,11.12,1.55,1.52,'252','DSP total')
text(s,11.1,3.05,1.55,1.25,'70%\nof 360',24,'green',True,PP_ALIGN.CENTER)
text(s,.92,5.98,11.6,.35,'VPU = 4 lanes × 10 DSPs + 6 shared scalar DSPs; FP32 adders use LUT logic.',18,'green',True)
takeaway(s,'One DSP per PE. VPU, quantization, column ends and control account for the other 124.')

# 19 -----------------------------------------------------------------
s=base('Idealized ceilings: define the assumptions first','Performance limits',
       'Analytical upper bounds; not measured end-to-end rates [S2, S4, S6]',
       'At200MHz:128 integer MAC/cycle=25.6GMAC/s when both columns are used; INT8 M1 head uses64MAC/cycle=12.8GMAC/s. '
       'Body linear projections=497614848MAC/token, head=254279680MAC. Decode projection-only ceiling=1/(body/25.6e9+head/12.8e9)=25.4429tok/s. '
       'For128 prompt tokens and one full head application:1/(body/25.6e9+head/(12.8e9*128))=51.0379prefilltok/s. '
       'Two128bit332.8125MHz read links provide10.65GB/s interface peak. Current measured reads94.6254MB/prefilltoken and572.775408MB/decodetoken give112.549/18.5937tok/s. '
       'The minimum of these two ceilings is an optimistic bound, not a throughput prediction. It ignores VPU/quantizer costs, finite pipelines, writes, arbitration, host overhead and DDR efficiency; '
       'the shared physical DDR controller can impose a lower ceiling. No uncertain physical DDR frequency is assumed.')
headers=['Reference ceiling','Prefill','Decode']
for x,w,v in ((.8,6.1,headers[0]),(7.05,2.1,headers[1]),(9.8,2.1,headers[2])):text(s,x,1.6,w,.4,v,23,'blue',True)
rows=[('MXU projections only',51.0379,25.4429),('HP read interfaces, today’s traffic',112.5491,18.5937),('Optimistic combined upper bound',51.0379,18.5937)]
for i,(label,p,d) in enumerate(rows):
    y=2.45+i*1.1
    rect(s,.75,y-.10,11.8,.83,'pg' if i==2 else 'pale','line')
    text(s,.95,y+.08,5.8,.5,label,21,'green' if i==2 else 'ink',i==2)
    text(s,7.15,y+.06,2,.5,('≤ ' if i==2 else '')+f'{p:.1f}',27,'green' if i==2 else 'blue',True)
    text(s,9.9,y+.06,2,.5,('≤ ' if i==2 else '')+f'{d:.1f}',27,'green' if i==2 else 'blue',True)
text(s,.95,5.55,11.5,.30,'Prefill applies the vocabulary head once; decode applies it at every step.',17,'blue')
text(s,.95,5.99,11.5,.30,'Bounds omit VPU / quantizer work, pipelines, writes, host overhead and DDR losses.',16,'muted')
takeaway(s,'Use the bounds as reference ceilings: ~51 prefill and ~18.6 decode tokens/s.')

# 20 -----------------------------------------------------------------
s=base('Latest achieved: 27.23 prefill and 11.73 decode tokens/s','Board benchmark',
       'Three-run medians, 5 Nov 2026; 128 prefill + 16 additional decode steps [S6]',
       'Exact device medians27.2283518856prefill/11.7305199988decode; wall25.7542646405/10.9106399745. '
       'Single-request batch1, context capacity256, prefill rows4, image rows6, INT4body/INT8head, FP32 vector/state, '
       'device greedy loop, compile-ahead and overlap enabled, inputs/programs/logits and run control via Ethernet. '
       'All3 full requests bit-identical to the quantized ISA reference including prefill/final logits and selected tokens. '
       'One-time model loading excluded. 16 decode steps follow a prefill seed, so17 output tokens if the seed is counted. '
       'Whole request wall median6.43694913s;16additionaldecode steps/time=2.48565/s. '
       'Reference bound is optimistic, not a measured target. Source: build/zu3eg/address_cache_20261105/repeat_summary.json and run*/result.json.')
for y,label,values,limit in ((1.72,'Prefill',[51.0379,27.22835,25.75426],55),(4.10,'Decode',[18.5937,11.73052,10.91064],55)):
    text(s,.8,y-.12,2.0,.4,label,26,'ink',True)
    for i,(name,val,col) in enumerate(zip(('Optimistic bound','FPGA execution','Wall clock'),values,('muted','blue','green'))):
        yy=y+.46+i*.47;text(s,1.00,yy,2.3,.3,name,16,col)
        rect(s,3.6,yy+.02,7.5*val/limit,.24,col,col,False)
        text(s,3.75+7.5*val/limit,yy-.03,1.1,.4,f'{val:.2f}',20,col,True)
text(s,9.55,5.97,3.1,.4,'Same horizontal scale',13,'muted')
takeaway(s,'Full 128 + 16 request: 6.44 s wall time. Model loading excluded; all three runs bit-exact.')

# 21 -----------------------------------------------------------------
s=base('The verified design, in one view','Closing', 'Source: final implementation and board logs [S5, S6]',
       'Resources from final routed design:61957LUT/70560=87.81%;57978FF/141120=41.08%;189.5BRAM36/216=87.73%;252DSP/360=70%. '
       '8816/8820CLB sites occupied=99.95%. Setup+0.001ns; hold reported0.000nsMET; pulse+0.002ns; zero timing failures. '
       'These margins are narrow; the deck reports a validated operating point, not guaranteed frequency headroom. '
       'Scale-cache lookup hit rates99.5132%prefill/99.4516%decode; read traffic94.6254/572.7754MB pertoken. '
       'Counter conditions can overlap useful computation and must not be summed as exclusive stall fractions. '
       'The baseline profile retained four VPU lanes; no FP16 datapath or third/fourth HP interface was used.')
for x,v,l,col in ((.75,'128','DSP-based PEs','blue'),(3.90,'4','FP32 VPU lanes','green'),(7.05,'2','Independent HP paths','blue'),(10.20,'200','Core clock, MHz','green')):metric(s,x,1.6,2.65,v,l,col)
card(s,.80,3.14,5.55,1.8,'MXU dataflow','ACT stationary in SRAM.\nWeights stream; column ends accumulate.','green',title_size=25,body_size=22)
card(s,6.92,3.14,5.55,1.8,'Verified implementation','87.81% LUT • 87.73% BRAM\n70% DSP • timing met at 200 MHz','blue',title_size=25,body_size=22)
text(s,1.0,5.48,11.4,.56,'Cache policy is improved. Finite pipelines, scheduling, bank access and shared DDR still matter.',23)
takeaway(s,'The model, the memory system and the execution units must be considered together.')

# 22 -----------------------------------------------------------------
s=base('Sources and reproducibility','References', 'Primary sources + local verification artifacts',
       'Deck generator: docs/presentations/zu3eg_architecture/build_presentation.py. '
       'All original architectural figures are embedded as full-resolution PNGs; PowerPoint crops are non-destructive. '
       'New schematic flows, tables and bars are editable PowerPoint shapes. '
       'Figure1 paper crop provenance in assets/source_manifest.json. Reference arithmetic in design_data.json.')
refs=[
 ('[S1] Gated DeltaNet paper','Yang, Kautz & Hatamizadeh. ICLR 2025. Fig. 1 right panel, cropped. CC BY 4.0.',PAPER),
 ('[S2] Qwen configuration','Official model dimensions, layer schedule and vocabulary.',CONFIG),
 ('[S3] Qwen model card','Selected non-thinking task scores; retrieved 9 November 2026.',MODEL),
 ('[S4] RTL and original diagrams','rtl/top, rtl/mem, rtl/mxu, rtl/vpu; docs/img/zu3eg_current/',None),
 ('[S5] Physical resource accounting','assets/dsp_cells.txt; latest hardware/utilization.rpt and timing.rpt',None),
 ('[S6] Board benchmark','build/zu3eg/address_cache_20261105/repeat_summary.json and run*/result.json',None),
]
for i,(label,body,url) in enumerate(refs):
    yy=1.48+i*.77;text(s,.8,yy,11.7,.32,label,19,'blue',True)
    b=text(s,.8,yy+.34,11.7,.38,body,16,'muted')
    if url:
        b.text_frame.paragraphs[0].runs[0].hyperlink.address=url
text(s,.8,6.35,11.6,.45,'Illustrative examples use unity effective scales and omit cycle-accurate latency.',17,'muted')

# Final artifact and machine-readable slide text for review.
path=OUT/'Qwen35_ZU3EG_RTL_Architecture.pptx';prs.save(path)
text_index=[]
for i,s in enumerate(prs.slides,1):
    text_index.append({'slide':i,'text':[sh.text for sh in s.shapes if sh.has_text_frame],
                       'notes':s.notes_slide.notes_text_frame.text})
(OUT/'slide_text.json').write_text(json.dumps(text_index,ensure_ascii=False,indent=2)+'\n')
print(f'SAVED {path} ({len(prs.slides)} slides)')
