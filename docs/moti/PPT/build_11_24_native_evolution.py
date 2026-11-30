"""Build the project update using the visual language of ../../11.3.pptx.

All content is editable PowerPoint text, tables, and vector shapes.
Run from any directory: python docs/PPT/build_11_24_native_evolution.py
"""

from pathlib import Path
from datetime import datetime, timezone
from copy import deepcopy

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt


ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
PPTX = OUT / "11.24-native-evolution.pptx"
prs = Presentation(ROOT / "11.3.pptx")
_note_template = Presentation()
_note_slide = _note_template.slides.add_slide(_note_template.slide_layouts[6])
NOTES_BODY = deepcopy(_note_slide.notes_slide.notes_placeholder._element)
for item in list(prs.slides._sldIdLst):
    prs.part.drop_rel(item.rId)
    prs.slides._sldIdLst.remove(item)

BLACK, GRAY, TEAL = "101010", "626B73", "008B7B"
PALE, LIGHT, WHITE = "E0F1EE", "F2F4F5", "FFFFFF"
FONT, TITLE_FONT = "等线", "等线 Light"
INDEX = []

SOURCES = {
    "P16": "git show c07c77e:incremental-dax/docs/RESULTS.md\n"
           "git show c07c77e:incremental-dax/docs/details/checkpoint.md\n"
           "git show c07c77e:incremental-dax/docs/details/data-path.md",
    "P17a": "git show ddd7038:incremental-dax/performance/17-inplace-dax-seal/docs/RESULTS.md\n"
            "git show ddd7038:incremental-dax/performance/17-inplace-dax-seal/docs/SUPPLEMENT.md",
    "P17b": "git show 5c717c0:incremental-dax/performance/17-inplace-dax-seal/docs/RESULTS.md",
    "H": "incremental-dax/performance/HISTORY.md\n"
         "incremental-dax/docs/CHANGES.md",
    "N13": "incremental-dax/performance/HISTORY.md\n"
           "incremental-dax/docs/FILE-ACCESS.md",
    "N20": "incremental-dax/performance/data/20261120-native-mapping/summary.json\n"
           "incremental-dax/docs/NATIVE-CHECKPOINT.md",
    "N24": "incremental-dax/performance/HISTORY.md\n"
           "incremental-dax/docs/CHANGES.md\n"
           "incremental-dax/performance/data/20261123-sparse-read-agent/final/analysis/",
}


def rgb(color):
    return RGBColor.from_string(color)


def format_run(run, size, color=BLACK, bold=False, font=FONT):
    run.font.name = font
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = rgb(color)
    rp = run._r.get_or_add_rPr()
    for key in ("a:ea", "a:cs"):
        element = rp.find(key, rp.nsmap)
        if element is None:
            element = OxmlElement(key)
            rp.append(element)
        element.set("typeface", font)
    rp.set("lang", "zh-CN")


def text(slide, value, x, y, w, h=.5, size=25, color=BLACK,
         bold=False, align=PP_ALIGN.LEFT, font=FONT):
    shape = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    shape.name = f"Text: {value[:32]}"
    tf = shape.text_frame
    tf.clear()
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = 0
    tf.margin_top = tf.margin_bottom = 0
    for i, line in enumerate(value.split("\n")):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = align
        p.line_spacing = 1.08
        p.space_before = p.space_after = Pt(0)
        run = p.add_run()
        run.text = line
        format_run(run, size, color, bold, font)
    return shape


def rect(slide, x, y, w, h, color=PALE):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    shape.fill.solid()
    shape.fill.fore_color.rgb = rgb(color)
    shape.line.fill.background()
    return shape


def slide(title, refs=(), note="", footer=""):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    s.background.fill.solid()
    s.background.fill.fore_color.rgb = rgb(WHITE)
    text(s, title, .917, .64, 11.5, .95, 44, font=TITLE_FONT)
    text(s, "11.24", 11.6, .27, .74, .30, 16, GRAY, align=PP_ALIGN.RIGHT)
    if footer:
        text(s, footer, 1.0, 7.00, 10.95, .28, 12, GRAY)
    text(s, f"{len(prs.slides):02d}", 12.0, 7.00, .35, .28, 12, GRAY, align=PP_ALIGN.RIGHT)
    source = "\n\n数据与技术来源：\n" + "\n\n".join(SOURCES[r] for r in refs)
    notes = s.notes_slide
    if notes.notes_text_frame is None:
        notes.shapes._spTree.append(deepcopy(NOTES_BODY))
    notes.notes_text_frame.text = note + source + "\n\n汇报日期：2026-11-24（Asia/Shanghai）。"
    INDEX.append({"slide": len(prs.slides), "title": title, "sources": list(refs)})
    return s


def bullets(s, groups, y=1.95, step=1.25, main_size=30, sub_size=25):
    for i, (main, sub) in enumerate(groups):
        row = y + i * step
        text(s, "•", 1.0, row, .24, .5, main_size)
        text(s, main, 1.28, row, 10.92, .53, main_size)
        if sub:
            text(s, "•", 1.32, row + .56, .24, .5, sub_size)
            text(s, sub, 1.6, row + .56, 10.6, .75, sub_size)


def banner(s, value, y=6.20, size=25):
    rect(s, 1.28, y, 10.92, .60)
    text(s, value, 1.42, y + .10, 10.64, .44, size, TEAL)


def flow(s, items, y=5.95, x=1.28, w=10.92, h=.70, size=24):
    gap = .42
    boxw = (w - gap * (len(items) - 1)) / len(items)
    for i, label in enumerate(items):
        xx = x + i * (boxw + gap)
        rect(s, xx, y, boxw, h)
        text(s, label, xx + .07, y + .12, boxw - .14, h - .13, size, TEAL, align=PP_ALIGN.CENTER)
        if i < len(items) - 1:
            text(s, "→", xx + boxw, y + .12, gap, .5, 26, GRAY, align=PP_ALIGN.CENTER)


def table(s, headers, rows, widths, y=2.05, row_h=.65, font=24, header_font=22):
    shape = s.shapes.add_table(len(rows) + 1, len(headers), Inches(1.0), Inches(y),
                               Inches(sum(widths)), Inches(row_h * (len(rows) + 1)))
    t = shape.table
    for i, width in enumerate(widths):
        t.columns[i].width = Inches(width)
    for i, values in enumerate([headers] + rows):
        t.rows[i].height = Inches(row_h)
        for j, value in enumerate(values):
            cell = t.cell(i, j)
            cell.fill.solid()
            cell.fill.fore_color.rgb = rgb(PALE if i == 0 else (WHITE if i % 2 else LIGHT))
            cell.margin_left = Inches(.14)
            cell.margin_right = Inches(.10)
            cell.margin_top = Inches(.06)
            cell.margin_bottom = Inches(.05)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.text_frame.word_wrap = True
            cell.text = str(value)
            for p in cell.text_frame.paragraphs:
                p.line_spacing = 1.08
                p.space_after = p.space_before = Pt(0)
                for run in p.runs:
                    format_run(run, header_font if i == 0 else font, TEAL if i == 0 else BLACK)
            tcpr = cell._tc.get_or_add_tcPr()
            for tag in ("a:lnL", "a:lnR", "a:lnT", "a:lnB"):
                line = OxmlElement(tag)
                line.append(OxmlElement("a:noFill"))
                tcpr.append(line)
    return shape


def bars(s, rows, max_value, y=2.05, unit="ms", label_width=2.75, step=.92):
    """rows: (label, value, color); bars start at a true zero baseline."""
    start = 1.0 + label_width
    width = 7.0
    for i, (label, value, color) in enumerate(rows):
        yy = y + i * step
        text(s, label, 1.0, yy + .05, label_width - .15, .50, 25)
        rect(s, start, yy + .05, width * value / max_value, .42, color)
        text(s, f"{value:,.2f} {unit}", start + width * value / max_value + .15, yy + .04, 1.70, .5, 24, color)


# 01 — Cover, using the same white/black/teal palette and theme as the reference.
s = slide("", note="主线：为什么从池前实现转向同页池；池解决了什么、为什么仍不适合作为当前主线；"
          "为什么用 native，以及真实 Agent 任务指出的下一步。不要将不同批次的绝对时间串成同配置趋势。")
text(s, "Incremental DAX", 1.28, 1.78, 10.9, .95, 48, font=TITLE_FONT)
text(s, "从同页池到原生缓存", 1.28, 2.90, 10.9, .90, 44, font=TITLE_FONT)
text(s, "技术取舍、性能证据与下一步", 1.32, 4.22, 10.8, .65, 30, GRAY)
flow(s, ["P16：自管私有缓存", "P17：同页池", "Native：原生缓存"], y=5.65, size=23)
text(s, "2026.11.24  ·  包含 11.23–24 工作区实验", 1.32, 6.64, 10.8, .35, 17, GRAY)

# 02
s = slide("项目目标：让多个 VM 共用正文", ("P16", "N13"),
    note="VM 即虚拟机。多个 Agent 从同一环境启动，大量源码、依赖与解释器是相同的。"
         "OverlayBD 已共享磁盘层，但普通访问会产生各 VM 的文件缓存。IDAX 让不可变文件页直接引用同一组宿主物理页。"
         "一个页通常为 4 KiB；DAX 表示通过设备页直接访问来源。普通 read 仍复制到应用缓冲；mmap 可直接映射。"
         "封层将当前写层固定成只读版本；以后修改使用新页，旧快照保持不变。",
    footer="背景：共享的是不可变文件正文；修改隔离，旧版本必须保持可恢复。")
bullets(s, [
    ("多台虚拟机（VM）反复读取相同文件", "目标：多个 VM 引用同一份物理页，减少重复缓存"),
    ("修改仍然属于各自的 VM", "首次修改建立私有页；封层后固定为可共享的只读版本"),
    ("评价完整使用成本", "同时看工具耗时、暂停、恢复后首读和实际物理内存"),
])
flow(s, ["共同的只读文件", "多个 VM 共享读取", "各自修改、独立快照"], y=6.10, size=24)

# 03
s = slide("三次选择：每次针对一个瓶颈", ("P16", "P17a", "N13", "N24"),
    note="P16=c07c77e，11月5日。P17规划=29b9eb4，实现=ddd7038，11月6日；"
         "5c717c0继续做KVM保留映射与memory完成。native规划1923c91，P1=d6bc545，P2=e666498，"
         "P3/P4=5ef19e7。11月20日2f3755c加入范围映射/EPT预建/文件THP。11月23–24的稀疏与Agent结果来自当前未提交工作区。",
    footer="时间线：11.05 P16 → 11.06 同页池 → 11.12–13 native → 11.20 映射 → 11.24 Agent。")
table(s, ["阶段", "当时要解决的问题", "采取的办法"], [
    ["P16：自管缓存", "首读仍要重建映射", "运行期准备 + 批量缺页"],
    ["P17：同页池", "需要保住物理页和映射", "池内写页，封层只改归属"],
    ["Native：主线", "私有状态与持久化重复", "普通缓存 + 原生索引"],
], [2.65, 4.40, 4.25], row_h=.88, font=23)
banner(s, "共同目标一直是：保住共享收益，减少一次版本切换的总成本。", y=5.85)

# 04
s = slide("为什么引入池：暂停后仍很慢", ("P16",),
    note="P16三轮中位数，256 MiB=65,536个4 KiB页。prepared在计时前完成fsync和来源登记。"
         "首遍每4 KiB页读一个字节，不是整文件带宽测试。暂停+首遍先在每轮相加再取中位数，"
         "分项中位数之和可以略有不同。共享fault-around将guest minor fault降到约1,026次，"
         "但页表安装和KVM二级转换仍有成本。P16不是全面落后：持续写完整暂停+首读65.24/159.95ms。",
    footer="来源：P16 / c07c77e；prepared 在计时前完成同步与登记，三轮中位数。")
table(s, ["256 MiB，准备完成", "P16", "OverlayBD"], [
    ["checkpoint 暂停", "18.58 ms", "20.89 ms"],
    ["恢复后首次遍历", "138.71 ms", "约 0.50 ms"],
    ["暂停 + 首次遍历", "157.26 ms", "21.38 ms"],
], [5.2, 3.05, 3.05], row_h=.71, font=26)
text(s, "数据已在内存里，应用仍要等待地址映射重新建立。", 1.28, 5.20, 10.92, .6, 28)
banner(s, "问题变成：封层能不能保留正在使用的那一页？", y=6.05)

# 05
s = slide("池方案：让同一页从可写变只读", ("P17a", "P17b"),
    note="宿主以tmpfs共享文件提供每代池，QEMU映射到固定guest物理地址。guest私有页从该设备窗口取得。"
         "封层前P由当前upper持有；封层后P作为不可变来源继续被父实例和消费者引用。"
         "下一代写分配Q，部分写复制P中未覆盖的字节；完整页覆盖可直接填充。"
         "同页封存只解决运行期页身份；数据仍需保存到OverlayBD以支持宿主重启恢复。",
    footer="来源：P17 / ddd7038；“同页”指封层前后的物理页身份相同。")
bullets(s, [
    ("写入直接进入我们管理的共享页面池", "宿主提供内存，VM 在固定地址使用它；当前页记为 P"),
    ("封层时保留 P，只收回写权限", "父 VM 和新 VM 都可继续引用 P，减少重新映射"),
    ("下一代修改进入新页 Q", "旧快照继续读 P；持久文件在同步或后台保存时写出"),
])
flow(s, ["P：当前可写页", "P：封存只读页", "继续读 P / 修改写 Q"], y=6.15, size=24)

# 06
s = slide("第一道障碍：还有第二层映射", ("P17a",),
    note="ddd7038正式mmap prepared三轮中位数：同构建原RAM路径暂停+首次读181.92ms，"
         "池154.46ms，OverlayBD21.34ms。这里的原RAM路径不是直接将P16旧报告拼进来。"
         "补充诊断：池guest minor fault=0，但首次遍历KVM pf_taken/pf_fixed均65,536，"
         "池首次遍历107.00ms。第一层是应用虚拟地址到guest物理页，第二层是KVM/EPT把guest物理地址映射到宿主页。",
    footer="来源：ddd7038 / RESULTS、SUPPLEMENT；256 MiB mmap prepared，三轮中位数。")
flow(s, ["应用地址", "VM 内物理地址", "宿主物理页"], y=1.97, h=.78, size=25)
text(s, "VM 内页表保住了，KVM 的二级映射仍被权限变更撤销。", 1.28, 3.02, 10.92, .66, 27)
table(s, ["暂停 + 首读", "原 RAM 路径", "第一版池", "OverlayBD"], [
    ["同轮对比", "181.92 ms", "154.46 ms", "21.34 ms"],
], [3.40, 2.65, 2.60, 2.65], y=4.10, row_h=.70, font=25)
banner(s, "首读仍有 65,536 次 KVM 缺页；保住同一页还不够。", y=6.05)

# 07
s = slide("池后来有效，但成本没有消失", ("P17b",),
    note="5c717c0在KVM保留映射基础上交付memory checkpoint。表为同轮256MiB mmap immediate，"
         "每项三个样本。durable=数据、索引、快照持久后恢复应用；memory=一致内存版本发布后恢复，"
         "后台再持久化。两种ACK不等价。memory相比本轮durable缩短暂停约77%，首读约0.7ms；"
         "但请求至持久化约1.6s。恢复后3秒混合写memory mmap1011MiB/s，对照1867MiB/s，"
         "后台保存和首次Q写会干扰应用。",
    footer="来源：P17 / 5c717c0；256 MiB mmap；内存确认只保证当前宿主内存版本，不代表已落盘。")
table(s, ["完成方式", "暂停", "首次读", "请求至持久化"], [
    ["池：落盘后恢复", "806.37 ms", "0.73 ms", "801.10 ms"],
    ["池：内存确认即恢复", "185.92 ms", "0.69 ms", "1,593.85 ms"],
    ["OverlayBD（落盘）", "810.53 ms", "0.59 ms", "809.70 ms"],
], [3.65, 2.40, 2.10, 3.15], row_h=.73, font=24)
text(s, "KVM 映射保留后，首读降到毫秒内。", 1.28, 5.28, 10.92, .53, 29)
banner(s, "提前恢复减少了暂停，后台写出、索引处理和下一代写入仍要付费。", y=6.10, size=24)

# 08
s = slide("池的代价：正文和状态都要管理", ("H", "N13"),
    note="11月11日active写集诊断：active pool265.164MiB，active upper.data265.168MiB，"
         "durable后sealed upper定向释放到49,152B，active重复仍在。默认4GiB设备窗口页描述64MiB/VM。"
         "需要区分池新增成本与历史自管upper成本：自管dirty/writeback/fence/mmap登记在P16已存在；"
         "P17改变页来源并新增池生命周期，但未移除它们。取消池本身也不会自动消除guest与宿主写回缓存两份正文。",
    footer="来源：11.11 历史结果 §4；active 写回后的驻留诊断，非全部正文的长期下限。")
bullets(s, [
    ("同一份写入，可能同时驻留两份正文", "256 MiB 写集：池约 265 MiB，持久 upper 缓存也约 265 MiB"),
    ("页池还需要地址、引用和跨代回收管理", "默认设备页描述约 64 MiB / VM；旧页要等映射与引用退出"),
    ("原有私有状态和持久化流程仍在", "脏页、写回序号、恢复记录与额外索引，需要继续维护一致"),
])
banner(s, "必须同时减少“池的成本”和“池之前就存在的重复职责”。", y=6.15)

# 09
s = slide("为什么不继续以池为主线", ("H",),
    note="不是证明池不可能成功，而是当时实现的综合成本未达到目标。11月9共享基础索引、"
         "11月10按需池/增量描述、11月11缓冲/描述去冗余已消除大量明显成本。"
         "四VM内存3984.83→1838.56MiB，对照1704.56MiB，为阶段消融Prettier单轮PFN扩大并集。"
         "下表读/fsync来自最终各一轮I/O；256MiB checkpoint最终诊断也各一轮，不能当成大样本结论。"
         "private热读没有后端请求，fsync差额来自同步协议和额外持久化，大checkpoint剩页级元数据处理。",
    footer="来源：11.11 历史结果 §4–6；读写/大写集为单轮诊断，内存为阶段消融。")
table(s, ["后续优化后的剩余差距", "池路径", "OverlayBD"], [
    ["4 KiB 私有热读吞吐", "4,014 MiB/s", "7,171 MiB/s"],
    ["周期写的累计 fsync 时间", "1,055.78 ms", "525.04 ms"],
    ["256 MiB 请求至持久化", "164.43 ms", "20.55 ms"],
], [5.55, 2.85, 2.90], row_h=.75, font=24)
text(s, "四 VM 内存已降低约 54%，仍为 1,839 / 1,705 MiB。", 1.28, 5.42, 10.92, .55, 27)
banner(s, "继续调参数不足以消除重复状态；下一步改“谁负责管理”。", y=6.18)

# 10
s = slide("Native：将职责交回原生路径", ("N13",),
    note="native不是简单撤掉池返回P16。P16私有页仍由idax_upper管理；native由inode address_space持有普通folio。"
         "共享不可变来源条目与普通folio放在同一mapping->i_pages。首次修改完成来源转换，稳定私有访问走普通路径。"
         "OverlayBD native index负责活动映射与恢复，封存配置描述层组合，不再构造第二套IDAX持久radix视图。"
         "原P16/池代码仍留仓库用于历史路径，native-*是显式入口；不代表物理删除所有旧模块。",
    footer="来源：native DESIGN §2–3、RESULTS §8；变化发生在 native 执行路径。")
table(s, ["管理对象", "P16 / 池路径", "Native"], [
    ["私有文件页", "自有 upper 与页状态", "Linux 普通文件缓存"],
    ["脏页与同步", "自有写回与恢复序号", "ext4 写回与日志"],
    ["持久地址映射", "额外 radix 视图", "OverlayBD 原生索引"],
    ["新增机制重点", "私有、共享与交接", "共享来源与映射转换"],
], [2.60, 4.40, 4.30], row_h=.75, font=23)
banner(s, "私有页建立以后，常规读写、同步和回收尽量走 Linux 原有路径。", y=6.20, size=24)

# 11
s = slide("当前封层：换页，但提前接好映射", ("N13", "N20"),
    note="设P为guest普通私有folio，H为宿主upper缓存页。先由ext4写回P到H；native seal保留H的inode与payload offset。"
         "clean可转换P从普通缓存退出，PTE改指H，XArray改为来源范围。封层前后应用地址可用，"
         "但底层物理页P→H，区别于池的同页P→P。已有共享条目保持，未驻留页不强行填入。"
         "pin、mlock等固定页保留普通folio及其写入权威性。当前把EPT预建与guest安装并行，THP形成大页二级映射。",
    footer="来源：NATIVE-CHECKPOINT；当前数据页来自 sealed upper 文件，物理页身份可以改变。")
bullets(s, [
    ("将当前可写层（upper）封成只读层", "保留原文件与正文位置，后续写入使用新的 upper"),
    ("将可转换的私有缓存切到宿主来源页", "已有共享页继续使用；固定或锁住的私有页保留普通缓存"),
    ("恢复应用前准备地址转换", "批量替换文件页表，同时预建 KVM 映射，并使用文件大页"),
])
flow(s, ["写回并封层", "解析、绑定来源", "并行准备映射", "恢复应用"], y=6.12, size=23)

# 12
s = slide("Native 初步收益：普通路径接近对照", ("N13",),
    note="11月13日已提交native结果。私有热读0.9989、周期同步写墙钟1.0220来自P2规定回归，"
         "E1普通buffered私有工作集，没有安装共享来源，故只能说明稳定私有路径。"
         "四VM内存比0.6132来自共同读256MiB、各改4MiB并checkpoint的E4。"
         "Prettier E6完整周期1.0139、内存0.9978，使用冻结的小源码工具序列，不是11月24的完整Agent环境。"
         "128KiB默认门槛下小源码保留普通缓存，所以这不是小文件正文共享带来的大幅加速。"
         "原池路径约2.2倍大块写吞吐未保留；P16的16线程矩阵没有做对应同配置重测。",
    footer="来源：11.13 native §12/16/18；比值 = native / OverlayBD，越低越好；各实验分别统计。")
table(s, ["同轮对照指标", "配对中位比", "含义"], [
    ["私有热读耗时", "0.999", "基本持平"],
    ["周期同步写耗时", "1.022", "额外同步差距显著收敛"],
    ["四 VM 部署内存", "0.613", "部署内存减少约 39%"],
    ["Prettier 精简工具完整周期", "1.014", "小文件流程基本持平"],
], [5.30, 2.15, 3.85], row_h=.72, font=24)
banner(s, "保住共享能力，但旧路径的大块写优势与所有负载收益并未自动保留。", y=6.15, size=23)

# 13
s = slide("11.20：把重访成本移到交接中", ("N20",),
    note="N0=11月13日native保存构建5ef19e7；N1=11月20日范围映射/EPT预建/fileTHP。"
         "不是P16与native直接AB。三轮交替配对，L1测量宿主24vCPU/24GiB，L2每台4vCPU/3GiB。"
         "E1覆盖保留两个别名的256MiB文件，4MiB和全覆盖。E2恢复含thaw与首读。"
         "表为各项绝对中位数；官方配对比值分别0.740/0.321/0.283，不能拿绝对中位数之商替代。"
         "N1热首读guest fault和来源EPT fault为0。N1全覆盖写比N0增加19.9%，稀疏完整冷读为N0的3.53倍。",
    footer="来源：11.20 E1/E2；N0 = 11.13 native，N1 = 11.20 native；三轮中位数，单位 ms。")
table(s, ["完整片段", "N0", "N1", "OverlayBD"], [
    ["4 MiB：暂停 + 重访", "83.60", "61.87", "48.06"],
    ["256 MiB：暂停 + 重访", "1,124.20", "360.78", "290.77"],
    ["完整恢复 + thaw + 首读", "989.37", "261.28", "354.69"],
], [5.15, 2.00, 2.10, 2.05], row_h=.77, font=25)
text(s, "256 MiB 封层后的首次重访：728.38 → 1.29 ms。", 1.28, 5.40, 10.92, .55, 28)
banner(s, "仍有代价：全覆盖写入 +19.9%；稀疏跳转冷读变为 3.53 倍。", y=6.17, size=24)

# 14
s = slide("11.24：稀疏直达，仍受冷取页限制", ("N24",),
    note="以下为11月23–24当前工作区结果，尚未提交；保留before构建，S三轮配对。"
         "稀疏4096页需求直接经过正常KVM来源fault，不再逐页等QEMU显式预建。"
         "before/after新测同环境826.698/670.001ms，不能与11月20日旧报告761.16ms直接拼趋势。"
         "官方配对稀疏比0.830目标<=0.60，顺序1.148目标<=1.05，两项耗时均未达标。"
         "filemap_fault557.805ms占诊断扫描642.933ms的86.8%；CPU或请求数改善不等于墙钟目标达成。",
    footer="来源：11.23–24 工作区 RESULTS §3；三轮配对，before 为本轮保存的旧构建。")
table(s, ["指标", "优化前", "优化后"], [
    ["逐页显式准备请求", "4,093", "0"],
    ["QEMU CPU", "1,000 ms", "130 ms"],
    ["稀疏完整冷读", "826.70 ms", "670.00 ms"],
    ["顺序完整冷读", "246.77 ms", "285.06 ms"],
], [5.15, 3.075, 3.075], row_h=.65, font=24)
text(s, "控制请求减少了，逐页等待宿主文件读入仍占主要时间。", 1.28, 5.52, 10.92, .55, 27)
banner(s, "稀疏与顺序两项耗时目标均未达到；下一步要减少实际的小 I/O。", y=6.22, size=24)

# 15
s = slide("真实 Agent：工具快不等于流程快", ("N24",),
    note="当前工作区S/A/B/C结果；A含真实环境6GiB任务盘、源码/解释器/依赖/Git与原临时目录。"
         "Prettier29动作、Sphinx35、Xarray35，含原有失败探索与测试结果；执行退出码及输出按冻结参考核对。"
         "端到端从backend/VM创建起，到最后工具完成，期间包含两次checkpoint；离线重开/字节验证在计时外。"
         "三轮交替配对。Prettier工具累计17.119/18.574s，Sphinx10.929/12.792s，Xarray47.259/43.524s。"
         "官方端到端配对比2.000/1.571/1.619，表中绝对中位数相除不一定一致。",
    footer="来源：11.23–24 工作区 A；完整 6 GiB 环境，3 轮；端到端包括启动、发现和两次 checkpoint。")
table(s, ["任务", "Native 端到端", "OverlayBD", "配对耗时比"], [
    ["Prettier #6604", "45.11 s", "22.29 s", "2.000"],
    ["Sphinx #7590", "25.53 s", "16.29 s", "1.571"],
    ["Xarray #6992", "75.65 s", "47.16 s", "1.619"],
], [3.70, 2.65, 2.60, 2.35], row_h=.77, font=25)
text(s, "Prettier、Sphinx 工具累计更快，端到端仍慢。", 1.28, 5.35, 10.92, .60, 29)
banner(s, "差额主要出现在：发现可共享文件、checkpoint 再发现与冷导入。", y=6.15, size=24)

# 16
s = slide("最大开销：反复扫描整棵目录树", ("N24",),
    note="RESULTS§4/§7：初始候选发现19.929/8.757/19.181s，扫描普通文件116872/57949/169108。"
         "Prettier仅选1245个>=128KiB候选，但已遍历116872文件，带来目录/inode/buffer与描述驻留。"
         "A两次checkpoint累计3.482/1.743/4.479s，对照0.091/0.084/0.114s；这里是累计两次不是单次。"
         "N20固定已选文件微基准不包含全任务根候选扫描，故微基准收益不能直接外推到完整Agent。"
         "Prettier普通guest Slab229.27/34.98MiB，设备描述50.41MiB。",
    footer="来源：11.23–24 工作区 A 与瓶颈排序；checkpoint 列是每条轨迹两次的累计耗时。")
table(s, ["任务", "扫描普通文件", "初始发现", "两次 checkpoint"], [
    ["Prettier", "116,872 个", "19.93 s", "3.48 / 0.09 s"],
    ["Sphinx", "57,949 个", "8.76 s", "1.74 / 0.08 s"],
    ["Xarray", "169,108 个", "19.18 s", "4.48 / 0.11 s"],
], [2.75, 3.00, 2.45, 3.10], row_h=.77, font=24)
text(s, "Prettier 扫描近 12 万个文件，只选出 1,245 个候选。", 1.28, 5.35, 10.92, .6, 27)
banner(s, "优先改为：随实际打开登记，checkpoint 只处理本轮新增与变化。", y=6.15, size=24)

# 17
s = slide("内存收益存在，但要连同时间看", ("N24",),
    note="B为Xarray一父三child四分支，前缀只执行一次，完整VM保存/恢复后并发执行后缀。"
         "三轮配对，组完成含最终checkpoint、进程退出与设备释放。峰值5404.730/6198.059MiB为cgroup采样峰值，"
         "配对比0.872。197226/171930MiB*s为独立内存观测轮扣除额外观测屏障后的内存积分，"
         "与峰值不是同一种观测。PFN按来源去重，逐对相同inode/offset的PFN相等。"
         "A末工具+3秒reporting PFN：Prettier1421.98/965.20MiB，Sphinx921.11/1075.88，Xarray1702.09/2175.25。"
         "C共同memory.high约4969MiB，两边均回收无OOM，group time仍约79.90/51.78s。",
    footer="来源：11.23–24 工作区 B；峰值来自正式轮采样，内存积分来自独立观测轮。")
table(s, ["Xarray 四分支", "Native", "OverlayBD"], [
    ["cgroup 峰值内存", "5,405 MiB", "6,198 MiB"],
    ["整组完成时间", "79.33 s", "51.11 s"],
    ["内存 × 持续时间", "197,226 MiB·s", "171,930 MiB·s"],
], [5.10, 3.10, 3.10], row_h=.78, font=25)
text(s, "峰值下降约 13%，但较长的启动和扫描提高了内存时间积分。", 1.28, 5.36, 10.92, .65, 26)
banner(s, "共享页相同并不保证总体更省；元数据、驻留时长和退出都要计入。", y=6.20, size=24)

# 18
s = slide("下一步：按端到端差额排序", ("N24", "N20"),
    note="这些是后续方向，不是已完成或已达成的目标。第一优先级初始全树发现，第二checkpoint再发现，"
         "第三冷来源取页/映射。具体实现候选：随文件打开登记inode，immutable层候选索引复用；"
         "维护本轮新增/私有范围集合，合并FIEMAP与binding；改进有界离散预读和已热范围映射，"
         "减少同步4KiB I/O，同时保留顺序批量路径。冷导入诊断平均源请求21.350/365.735KiB，"
         "源读请求12868/1888，少读字节但请求多6.8倍。"
         "次级：首次写范围拆分与别名更新、批量来源引用回收。它们按真实占比推进，不能取代当前秒级主要差额。",
    footer="验收：同一真实轨迹比较端到端、完整暂停、首工具、PFN、峰值及内存时间积分。")
bullets(s, [
    ("1. 去掉启动时的全树候选扫描", "随文件打开增量登记；复用不可变层的候选信息"),
    ("2. checkpoint 只处理新增和变化的范围", "维护本轮集合，减少重复目录扫描、布局查询和绑定"),
    ("3. 合并冷来源的小 I/O，保住顺序读", "有界离散预读 + 热范围复用；分别检查稀疏与顺序耗时"),
])
banner(s, "先消除秒级扫描，再按占比优化首次写、映射和回收。", y=6.15)

# 19 — Appendix: technical comparison, useful for questions.
s = slide("附录：三条路线的实际取舍", ("P16", "P17a", "P17b", "N13", "N20"),
    note="P16私有页来自普通guest RAM但自管；池来自宿主tmpfs设备窗口且仍自管；native是普通inode缓存。"
         "封层guest私有P与宿主H的关系：P16 P→H且恢复后fault；池P→P；native P→H但预先转换映射。"
         "P16和native已交付路径均以durable filesystem checkpoint为主。池memory ACK依赖宿主池存活，"
         "不能与durable持久边界等同。native按实际来源登记设备描述，并不等于不再有描述元数据。"
         "LogStructured重复覆盖保留历史写，P16Hybrid稳定槽可复用原位置。",
    footer="实现对比；P16 / 池 / native 性能来自不同批次，不构成同环境直接 A/B。")
table(s, ["对象 / 行为", "P16", "池", "Native"], [
    ["私有页管理", "自有 upper", "自有 upper + 池", "inode 普通缓存"],
    ["封层时物理页", "P → H", "P → P", "P → H"],
    ["地址映射", "恢复后重建", "尽量保留两层", "换页 + 预建映射"],
    ["持久视图", "自有 radix", "自有 radix", "原生索引"],
    ["持久写层", "稳定槽覆写", "稳定槽 + 池正文", "日志追加 upper"],
], [2.50, 2.85, 3.00, 2.95], y=1.95, row_h=.72, font=22)
text(s, "P：VM 私有页；H：宿主 upper 文件页。", 1.28, 6.46, 10.92, .38, 21, GRAY)

# 20
s = slide("附录：性能比较需要同一口径", ("P16", "P17a", "N13", "N20", "N24"),
    note="P16性能VM16vCPU/4GiB，P17池3GiB普通RAM+设备池vs原RAM/OverlayBD4GiB。"
         "11月13native4vCPU/3GiB根宿主，11月20与24在L1嵌套测量宿主内运行4vCPU/3GiB。"
         "各轮CPU绑核、governor、free-page reporting、RCU和数据集也不同。"
         "P16 prepared提前fsync与来源登记；N20E1把freeze/writeback计入暂停；N24全环境还计目录发现。"
         "表中时间分项独立取中位数，不能强行求和；官方比值先逐对计算再取中位数。"
         "PFN正文缓存、部署并集、进程PSS、cgroup峰值和MiB*s不同，不能混算。",
    footer="引用原则：保留原始批次、前置状态、统计范围和配对规则；来源详见各页备注。")
bullets(s, [
    ("不要跨报告直接相减毫秒数", "P16 是 16 vCPU；当前实验是 4 vCPU，且后者有嵌套环境"),
    ("暂停必须说明之前和之后做了什么", "预同步、目录发现、映射准备、恢复后首读都可能改变边界"),
    ("内存必须说明统计对象和存活时间", "正文缓存、整套物理并集、峰值和内存时间积分分别报告"),
])
banner(s, "尚缺：P16 与当前 native 在同一环境、同一轨迹下的直接配对。", y=6.15, size=24)

# 21
s = slide("附录：版本与证据索引", ("P16", "P17a", "P17b", "H", "N13", "N20", "N24"),
    note="全部图形均由可编辑PowerPoint文本/表格/矩形构成。此PPT无新性能测量，复述仓库已有实验。"
         "11月24工作区实验虽然未提交，但RESULTS、配置与results/final/analysis均已在本地存在；"
         "本报告按日期单独标记，未混称为2f3755c已提交结果。构建脚本保留于docs/PPT/build_11_24_native_evolution.py。",
    footer="每页备注包含完整文件路径、历史 git show 入口与讲解口径；未运行新的性能实验。")
table(s, ["阶段", "版本 / 日期", "结果文档"], [
    ["池前 P16", "c07c77e · 11.05", "历史 docs/RESULTS.md"],
    ["同页池 / KVM 保留", "ddd7038 / 5c717c0", "历史 P17 / RESULTS、SUPPLEMENT"],
    ["池后期优化", "7d2ec06 · 11.11", "history/RESULTS.md"],
    ["Native P1–P4", "11.12–13", "11.12 native / RESULTS.md"],
    ["范围映射 / 文件大页", "2f3755c · 11.20", "11.20 mapping / RESULTS.md"],
    ["稀疏 / 真实 Agent", "工作区 · 11.23–24", "11.23 sparse-agent / RESULTS.md"],
], [2.80, 3.10, 5.40], y=1.85, row_h=.68, font=19, header_font=20)
text(s, "历史文件用 git show <提交>:<路径> 读取；完整路径见备注。", 1.28, 6.68, 10.92, .25, 16, GRAY)

prs.core_properties.title = "Incremental DAX：从同页池到原生缓存"
prs.core_properties.subject = "P16、共享页面池、Native 的技术取舍与性能证据"
prs.core_properties.author = "Incremental DAX"
prs.core_properties.keywords = "Incremental DAX, P16, pool, native, checkpoint, Agent"
prs.core_properties.comments = "Style based on repository root 11.3.pptx. Sources and speaker notes included."
prs.core_properties.modified = datetime(2026, 11, 24, tzinfo=timezone.utc)
prs.save(PPTX)

import json
(OUT / "11.24-native-evolution.index.json").write_text(
    json.dumps({"presentation": PPTX.name, "slides": INDEX}, ensure_ascii=False, indent=2), encoding="utf-8"
)
print(f"Saved {PPTX} ({len(prs.slides)} slides)")
