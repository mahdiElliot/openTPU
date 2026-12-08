"""Render the current ZU3EG architecture as SVG, PDF and high-resolution PNG.

Uses the standard-library XML/ctypes interfaces to system librsvg and Cairo.
Run: python3 -m tools.zu3eg.draw_architecture
"""
import argparse
import ctypes as C
import ctypes.util
import json
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
NS = 'http://www.w3.org/2000/svg'
ET.register_namespace('', NS)
INK = '#172536'
MUTED = '#536273'
BLUE = '#285a86'
GREEN = '#337361'
ORANGE = '#a0692c'
BORDER = '#9aa8b6'


class Figure:
    def __init__(self, width, height, title, subtitle, description):
        self.w, self.h = width, height
        self.root = ET.Element(f'{{{NS}}}svg', {
            'width': '220mm', 'height': f'{220*height/width:.3f}mm',
            'viewBox': f'0 0 {width} {height}', 'role': 'img',
            'aria-labelledby': 'title description'})
        self.el('title', {'id': 'title'}, title)
        self.el('desc', {'id': 'description'}, description)
        defs = self.el('defs')
        for color, name in ((INK, 'data'), (BLUE, 'blue'), (GREEN, 'green'),
                            (ORANGE, 'sum'), (MUTED, 'control')):
            for reverse in (False, True):
                marker = self.el('marker', {'id': name+('-back' if reverse else ''),
                    'viewBox': '0 0 10 10', 'refX': '1' if reverse else '9', 'refY': '5',
                    'markerWidth': '6', 'markerHeight': '6', 'orient': 'auto'}, parent=defs)
                self.el('path', {'d': 'M10,0 L0,5 L10,10 Z' if reverse else 'M0,0 L10,5 L0,10 Z',
                                 'fill': color}, parent=marker)
        self.rect(0, 0, width, height, fill='white', stroke='none')
        self.text(55, 62, title, size=38, weight=650)
        self.text(55, 105, subtitle, size=23, fill=MUTED)

    def el(self, tag, attrs=None, text=None, parent=None):
        node = ET.SubElement(self.root if parent is None else parent,
                             f'{{{NS}}}{tag}', {k: str(v) for k,v in (attrs or {}).items()})
        if text is not None:
            node.text = text
        return node

    def rect(self, x, y, w, h, fill='white', stroke=BORDER, dash=None, radius=9, sw=1.8):
        a = {'x': x, 'y': y, 'width': w, 'height': h, 'rx': radius,
             'fill': fill, 'stroke': stroke, 'stroke-width': sw}
        if dash:
            a['stroke-dasharray'] = dash
        return self.el('rect', a)

    def text(self, x, y, value, size=24, weight=400, fill=INK, anchor='start'):
        return self.el('text', {'x': x, 'y': y, 'font-family': 'DejaVu Sans, sans-serif',
            'font-size': size, 'font-weight': weight, 'fill': fill, 'text-anchor': anchor}, value)

    def lines(self, x, y, values, size=23, gap=32, fill=INK, anchor='middle'):
        for i, value in enumerate(values):
            self.text(x, y+i*gap, value, size=size, fill=fill, anchor=anchor)

    def box(self, x, y, w, h, title, body=(), fill='#f3f6f9', color=BLUE,
            title_size=27, body_size=23, dash=None):
        self.rect(x, y, w, h, fill=fill, stroke=color, dash=dash)
        self.text(x+w/2, y+40, title, size=title_size, weight=650, fill=color, anchor='middle')
        self.lines(x+w/2, y+79, body, size=body_size, gap=31)

    def path(self, points, color=INK, dashed=False, arrow=True, both=False, width=2.6):
        d = 'M ' + ' L '.join(f'{x},{y}' for x,y in points)
        key = {INK:'data', BLUE:'blue', GREEN:'green', ORANGE:'sum', MUTED:'control'}[color]
        a = {'d': d, 'fill':'none', 'stroke':color, 'stroke-width':width,
             'stroke-linejoin':'round', 'stroke-linecap':'round'}
        if dashed:
            a['stroke-dasharray'] = '9 7'
        if arrow:
            a['marker-end'] = f'url(#{key})'
        if both:
            a['marker-start'] = f'url(#{key}-back)'
        self.el('path', a)

    def dot(self, x, y, color=MUTED):
        self.el('circle', {'cx': x, 'cy':y, 'r':4.3, 'fill':color})

    def port(self, x, y, label, subtitle):
        self.rect(x, y, 120, 60, fill='white', stroke=BLUE)
        self.text(x+60, y+39, label, size=28, weight=650, fill=BLUE, anchor='middle')
        self.text(x+60, y+88, subtitle, size=21, fill=MUTED, anchor='middle')

    def save(self, path):
        ET.indent(self.root, space='  ')
        ET.ElementTree(self.root).write(path, encoding='utf-8', xml_declaration=True)


def accelerator(c):
    a, p = c['arch'], c['rtl_parameters']
    f = Figure(1600, 1400, 'Accelerator architecture',
        f'MYS-ZU3EG K2  |  {a["D"]} × {a["MCOLS"]} PEs  |  {a["LANES"]} FP32 lanes  |  {c["core_mhz"]:g} MHz',
        'Current openTPU programmable-logic architecture. Solid paths carry data and dashed paths carry control. '
        'DSTEP and STREAM share the four-lane VPU. A, B and SW are logical DRAM channels, not physical HP ports.')
    f.rect(35, 130, 1530, 1155, fill='#fcfdff', stroke=BORDER, radius=13)
    f.text(62, 166, 'PROGRAMMABLE LOGIC  ·  one accelerator slice', size=23, weight=600, fill=MUTED)
    f.box(80, 200, 300, 140, 'Instruction memory', ['32K × 32-bit words', 'DRAM program loader'], fill='#f0f3f7', color=MUTED, title_size=25)
    f.box(460, 200, 650, 140, 'Sequencer and dependency scheduler',
          ['8-entry window • pipelined footprint checks', 'Unit dispatch, register control and loop execution'], title_size=27)
    f.box(1200, 200, 320, 140, 'Control and counters',
          ['AXI4-Lite registers', 'Cache / fence diagnostics'], fill='#f0f3f7', color=MUTED, title_size=25, body_size=22)
    f.path([(380,270),(460,270)], color=MUTED, dashed=True)
    f.path([(1200,270),(1110,270)], color=MUTED, dashed=True, both=True)
    f.box(80, 400, 1440, 135, 'Shared tensor scratchpad (TMEM)',
          ['64K × 32-bit words (256 KiB) • single copy • 4 banks × 4 hashed sub-banks • read replay'],
          fill='#eaf3f0', color=GREEN, title_size=30, body_size=24)
    # Command spine is deliberately separated from the data connectors.
    f.path([(785,340),(785,365),(52,365),(52,605),(1500,605)], color=MUTED, dashed=True, arrow=False, width=2)
    for x in (100,480,930,1260):
        f.dot(x,605)
        f.path([(x,605),(x,665)], color=MUTED, dashed=True, both=True, width=2)
    f.text(580,590,'Commands / completion status',size=22,fill=MUTED)
    f.box(80,665,300,220,'DMA / stream mover',
          ['DRAM ↔ TMEM transfers', 'Stream fill and gather', 'DeltaNet state read/write'], title_size=24, body_size=22)
    f.box(460,665,370,220,'Four-lane FP32 VPU',
          ['Vector / composite operations', 'Fused DSTEP / STREAM', 'Dot A → Δ → Update → Dot Q',
           'Shared reduction arithmetic', '128 × 128 FP32 state heads'],
          fill='#eaf3f0', color=GREEN, title_size=27, body_size=22)
    f.box(910,665,260,220,'Quantizer',
          ['QACT / QST', 'Activation packing', 'Scale generation'], title_size=27, body_size=23)
    f.box(1240,665,280,220,'Systolic MXU',
          ['64 × 2 PEs = 128', 'INT48 accumulation', 'FP32 epilogue (E = 1)'], title_size=26, body_size=22)
    for x in (245,650,1040,1380):
        f.path([(x,535),(x,665)], color=GREEN, both=x != 1040)
    f.text(310,565,'Tensor data',size=22,fill=GREEN)
    f.path([(380,780),(460,780)], color=GREEN, both=True)
    f.text(420,761,'stream',size=20,fill=GREEN,anchor='middle')
    f.box(910,955,260,135,'ACT RAM',
          [f'{a["ACT_ROWS"]} rows × {a["ACT_BLOCKS"]} blocks', 'Int8 + scale records'], body_size=20)
    f.path([(1040,885),(1040,955)])
    f.text(1058,928,'QACT',size=21)
    f.path([(1170,1020),(1205,1020),(1205,825),(1240,825)])
    f.box(1240,955,280,165,'MXU input queues',
          ['Decoupled A / B issuance', f'Weight FIFO: {p["FIFO_DEPTH"]} entries',
           'Row-group weight replay'], title_size=24, body_size=21)
    f.path([(1380,955),(1380,885)])
    f.text(1395,927,'Weights / scales',size=20)
    f.box(80,1000,560,140,'B-port arbiter / program loader',
          ['DMA, MXU and loader requests', 'Tagged returns • completion fences'], color=MUTED,
          fill='#f0f3f7', title_size=25, body_size=22)
    f.path([(245,885),(245,1000)],both=True)
    f.box(680,955,195,210,'ISA program',
          ['ARGMAX (VPU)', 'RLD / LOOP (SEQ)', 'FP32 embedding', 'fetch (DMA)'],
          color=MUTED, fill='white', title_size=23, body_size=19, dash='7 6')
    # Logical connectors continue to the memory-system figure.
    f.port(185,1180,'B','Bulk / weights / programs')
    f.path([(245,1140),(245,1180)],both=True)
    f.port(1260,1180,'A','32 B scales')
    f.path([(1320,1180),(1320,1120)],both=True)
    f.port(1400,1180,'B','64 B weights')
    f.path([(1460,1180),(1460,1120)],both=True)
    f.port(975,1180,'SW','32-bit scalar stores')
    f.path([(910,825),(885,825),(885,1150),(1035,1150),(1035,1180)])
    f.path([(70,1320),(150,1320)],color=GREEN,both=True)
    f.text(167,1328,'Data',size=22)
    f.path([(300,1320),(380,1320)],color=MUTED,dashed=True)
    f.text(398,1328,'Control',size=22)
    f.text(620,1328,'A / B / SW: logical channels; repeated B labels share one arbitrated port.',size=20,fill=MUTED)
    f.text(55,1371,'Qwen3.5-0.8B: INT4 transformer weights • INT8 head • FP32 vector / state arithmetic',size=22,fill=MUTED)
    return f


def connections(c):
    f = Figure(1760, 1390, 'DRAM and AXI connections',
        'Independent HP0 / HP1 paths • asynchronous clock crossing before width conversion',
        'Each 256-bit AXI master crosses from 200 MHz to 332.8125 MHz before downsizing to 128 bits. '
        'HP0 and HP1 share a PS DDR controller and one 2-GiB DDR4 memory. DDR physical clocks are unchanged. '
        'Weights use either path, DMA uses HP0, scales and scalar stores use HP1.')
    # Background clock bands stop at the HP interface, not at the DDR controller.
    f.rect(28,155,607,840,fill='#f0f5fa',stroke='none',radius=0)
    f.rect(635,155,590,840,fill='#f0f6f1',stroke='none',radius=0)
    f.text(55,192,f'PL core domain  ·  {c["core_mhz"]:g} MHz',size=26,weight=600,fill=BLUE)
    f.text(770,192,f'HP AXI  ·  {c["mem_mhz"]} MHz',size=26,weight=600,fill=GREEN)
    f.path([(635,210),(635,992)],color=MUTED,dashed=True,arrow=False,width=1.6)
    f.rect(1030,220,445,940,fill='none',stroke=BORDER,dash='10 7',radius=12)
    f.text(1050,252,'Zynq processing system (PS)',size=24,weight=600,fill=MUTED)
    f.rect(50,225,420,745,fill='white',stroke=BLUE,radius=11)
    f.text(260,265,'Two-path memory adapter',size=27,weight=650,fill=BLUE,anchor='middle')
    f.box(80,295,360,135,'Adaptive burst routing',
          ['512 B weight regions', 'Ordered tagged responses'],title_size=26,body_size=23)
    f.path([(260,430),(260,450)],color=BLUE,arrow=False)
    f.dot(260,450,color=BLUE)
    f.path([(260,450),(260,485)],color=BLUE)
    f.path([(260,450),(65,450),(65,835),(80,835)],color=BLUE)
    f.box(80,485,360,150,'HP0 bridge',
          ['Weights; DMA reads / writes', '16 read credits; 4 write credits'],title_size=27,body_size=21)
    f.box(80,740,360,200,'HP1 bridge',
          ['Weights (B); scales (A); SW writes', '16 read credits; 4 write credits'],title_size=27,body_size=20)
    f.rect(104,860,312,58,fill='#eaf3f0',stroke=GREEN,radius=7)
    f.text(260,898,'Scale cache  ·  1 KiB',size=25,weight=600,fill=GREEN,anchor='middle')
    f.text(260,962,'Cache applies to A reads only',size=20,fill=MUTED,anchor='middle')
    for center, label in ((560,'0'),(840,'1')):
        f.box(540,center-80,190,160,'AXI CDC',
              ['256 → 256 bit', 'Asynchronous', '3 sync stages'],title_size=27,body_size=21)
        f.box(780,center-80,210,160,'AXI downsizer',
              ['256 → 128 bit', 'At the HP clock'],title_size=23,body_size=22)
        f.box(1050,center-60,160,120,'HP'+label,['128-bit AXI4'],
              fill='#f4f5f7',color=MUTED,title_size=30,body_size=20)
        f.path([(440,center),(540,center)],both=True)
        f.path([(730,center),(780,center)],both=True)
        f.path([(990,center),(1050,center)],both=True)
        f.text(482,center-18,'256 b',size=20,anchor='middle')
        f.text(1020,center-18,'128 b',size=20,anchor='middle')
    f.box(1270,620,180,170,'PS DDR',
          ['controller', 'Shared'],fill='#f4f5f7',color=MUTED,title_size=28,body_size=25)
    f.path([(1210,560),(1240,560),(1240,660),(1270,660)],both=True)
    f.path([(1210,840),(1240,840),(1240,750),(1270,750)],both=True)
    f.box(1510,620,200,170,'2 GiB',
          ['PS DDR4', 'External memory'],fill='#f0f3f7',color=MUTED,title_size=34,body_size=22)
    f.path([(1450,705),(1510,705)],both=True)
    f.text(1480,684,'DDR4',size=20,anchor='middle')
    f.lines(1610,835,['Weights, states,','embeddings and','programs'],size=22,fill=MUTED)
    f.box(1510,280,200,100,'Host PC',['Inputs / outputs'],fill='white',color=MUTED,title_size=27,body_size=22)
    f.box(1270,375,180,160,'A53 + GEM3',
          ['Bare-metal', 'Ethernet', 'monitor'],fill='#f4f5f7',color=MUTED,title_size=23,body_size=20)
    f.path([(1510,330),(1460,330),(1460,430),(1450,430)],both=True)
    f.text(1355,311,'Ethernet',size=23,fill=MUTED,anchor='middle')
    f.path([(1360,535),(1360,620)],both=True)
    f.text(1380,583,'DDR I/O',size=20,fill=MUTED)
    f.box(1050,1050,400,110,'PS control master',
          ['M_AXI_HPM0_LPD • 32-bit'],fill='#f4f5f7',color=MUTED,title_size=25,body_size=23)
    f.box(540,1050,450,110,'AXI4-Lite interconnect',
          ['32-bit control • 200 MHz'],fill='#f4f5f7',color=MUTED,title_size=25,body_size=23)
    f.box(50,1050,420,110,'Accelerator CSRs',
          ['Run / loader; cache / fence counters'],fill='#f4f5f7',color=MUTED,title_size=25,body_size=20)
    f.path([(1050,1105),(990,1105)],color=MUTED,dashed=True,both=True)
    f.path([(540,1105),(470,1105)],color=MUTED,dashed=True,both=True)
    f.text(1280,1196,'HP2 / HP3 disabled',size=23,fill=MUTED,anchor='middle')
    f.rect(50,1200,940,113,fill='#eaf3f0',stroke=GREEN,radius=8)
    f.text(75,1233,'Address-aware scale-cache coherence',size=25,weight=650,fill=GREEN)
    f.text(75,1265,'Overlapping writes invalidate resident / in-flight scale regions.',size=22)
    f.text(75,1295,'Unrelated writes preserve hits; pending addresses are tracked through BRESP.',size=21)
    f.lines(1260,1252,['Clock generation: PS PL0 100 MHz', '→ two independent PL MMCMs', '→ core 200 MHz; HP AXI 332.8125 MHz'],size=22,fill=MUTED)
    f.text(55,1357,'Both HP ports share the same DDR controller. The physical DDR clock remains unchanged.',size=23,fill=MUTED)
    return f


class Rectangle(C.Structure):
    _fields_ = [(name,C.c_double) for name in ('x','y','width','height')]


def export(svg, figure, scale=2.5):
    """Render with librsvg; PDF remains vector, PNG is rendered at high resolution."""
    rsvg = C.CDLL(C.util.find_library('rsvg-2'))
    cairo = C.CDLL(C.util.find_library('cairo'))
    gobject = C.CDLL(C.util.find_library('gobject-2.0'))
    def bind(lib,name,types,result):
        fn=getattr(lib,name);fn.argtypes=types;fn.restype=result;return fn
    handle_new=bind(rsvg,'rsvg_handle_new_from_file',[C.c_char_p,C.POINTER(C.c_void_p)],C.c_void_p)
    render=bind(rsvg,'rsvg_handle_render_document',[C.c_void_p,C.c_void_p,C.POINTER(Rectangle),C.POINTER(C.c_void_p)],C.c_int)
    create_image=bind(cairo,'cairo_image_surface_create',[C.c_int,C.c_int,C.c_int],C.c_void_p)
    create_pdf=bind(cairo,'cairo_pdf_surface_create',[C.c_char_p,C.c_double,C.c_double],C.c_void_p)
    create_context=bind(cairo,'cairo_create',[C.c_void_p],C.c_void_p)
    destroy_context=bind(cairo,'cairo_destroy',[C.c_void_p],None)
    destroy_surface=bind(cairo,'cairo_surface_destroy',[C.c_void_p],None)
    finish=bind(cairo,'cairo_surface_finish',[C.c_void_p],None)
    write_png=bind(cairo,'cairo_surface_write_to_png',[C.c_void_p,C.c_char_p],C.c_int)
    status=bind(cairo,'cairo_status',[C.c_void_p],C.c_int)
    unref=bind(gobject,'g_object_unref',[C.c_void_p],None)
    error=C.c_void_p();handle=handle_new(str(svg.resolve()).encode(),C.byref(error))
    if not handle:
        raise RuntimeError(f'Cannot load {svg}')
    try:
        for fmt in ('png','pdf'):
            if fmt=='png':
                w,h=round(figure.w*scale),round(figure.h*scale)
                surface=create_image(0,w,h)
            else:
                width_mm=float(figure.root.get('width').removesuffix('mm'))
                w=width_mm/25.4*72;h=w*figure.h/figure.w
                surface=create_pdf(str(svg.with_suffix('.pdf').resolve()).encode(),w,h)
            context=create_context(surface)
            try:
                if not render(handle,context,C.byref(Rectangle(0,0,w,h)),C.byref(error)) or status(context):
                    raise RuntimeError(f'Render failed: {svg}')
                if fmt=='png' and write_png(surface,str(svg.with_suffix('.png').resolve()).encode()):
                    raise RuntimeError('PNG export failed')
                finish(surface)
            finally:
                destroy_context(context);destroy_surface(surface)
    finally:
        unref(handle)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--configuration',type=Path,default=ROOT/'build/zu3eg/address_cache_20261105/hardware/configuration.json')
    parser.add_argument('--out',type=Path,default=ROOT/'docs/img/zu3eg_current')
    args=parser.parse_args();c=json.loads(args.configuration.read_text())
    required={'D':64,'MCOLS':2,'LANES':4,'TMEM_WORDS':65536,'IMEM_WORDS':32768,'ACT_ROWS':6,'ACT_BLOCKS':96,'FIFO_DEPTH':128}
    assert all(c['arch'].get(k,c['rtl_parameters'].get(k))==v for k,v in required.items()),'Figure layout targets the current validated profile'
    assert c['hp_ports']==[0,1] and c['arch']['DSTEP'] and c['arch']['STREAM']
    assert c['core_mhz']==200 and c['mem_mhz']==332.8125 and c['scale_cache_lines']==32
    assert c['adaptive_weights'] and c['memory_stats'] and c['separate_mmcm']
    expected={'WIN':8,'MXU_E':1,'TMEM_NSB':4,'TMEM_SBH':1,'TMEM_PMP':0,
              'AXI_DATA_WIDTH':256,'BRIDGE_READ_DEPTH':16,'BRIDGE_WRITE_DEPTH':4,'BRIDGE_READ_CHUNKS':8}
    assert all(c['rtl_parameters'][k]==v for k,v in expected.items())
    args.out.mkdir(parents=True,exist_ok=True)
    for name,builder in (('accelerator_architecture',accelerator),('dram_axi_connections',connections)):
        path=args.out/(name+'.svg');fig=builder(c);fig.save(path);export(path,fig)
        print(path)
    manifest={k:c[k] for k in ('target','arch','core_mhz','mem_mhz','hp_ports','scale_cache_lines','scale_cache_coherence')}
    manifest['source_configuration']=str(args.configuration.relative_to(ROOT) if args.configuration.is_relative_to(ROOT) else args.configuration)
    manifest['rtl_sources']=['rtl/top/otpu_slice.sv','rtl/boards/mys-zu3eg/otpu_ps_dram_multi.sv','rtl/boards/mys-zu3eg/otpu_ps_dram.sv','boards/mys-zu3eg/build.tcl']
    (args.out/'configuration.json').write_text(json.dumps(manifest,indent=2)+'\n')


if __name__=='__main__':
    main()
