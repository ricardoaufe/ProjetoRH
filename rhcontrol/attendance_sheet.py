"""
Lista de presença (Form40B Rev.18) preenchida a partir do modelo em Excel.

O arquivo é montado editando o XML de dentro do .xlsx (um .zip): o openpyxl,
ao salvar, apagaria o logo (WMF) do modelo real da empresa. Tudo o que não é
preenchido aqui é copiado byte a byte do modelo.

O sistema preenche o cabeçalho com o que foi cadastrado no treinamento
(tema, responsável, aprovação, levantamento da necessidade, objetivo, local,
tipo, eficácia, equipamentos, documentos de apoio, datas, horário, instrutor,
integração, On The Job) e a lista com os participantes previstos; o que ficar
em branco o RH completa no Excel. A ficha do On The Job (aba VERSO) é um arquivo separado, em branco.
"""
import math
import re
import unicodedata
import zipfile
from io import BytesIO
from posixpath import dirname, join, normpath
from xml.sax.saxutils import escape, unescape

from django.conf import settings
from django.utils import timezone

from rhcontrol.models import Employee, Occurrence

# --- Mapa de células do Form40B Rev.18 -------------------------------------
FRONT_SHEET = "FRENTE"
BACK_SHEET = "VERSO"  # ficha do On The Job, baixada à parte e em branco

CELL_THEME = "B5"            # "Tema/ Treinamento: "
CELL_GOAL = "B15"            # "Objetivo do Treinamento: "
CELL_LOCATION = "B17"        # "☐ Interno ... ☐ Externo"
CELL_ON_THE_JOB = "B25"      # "☐ Sim        ☐ Não"
CELL_DATE = "B37"            # " Data Realização: "
CELL_INTEGRATION = "J12"     # "(   )Integração"

CELL_REQUESTING_AREA = "B6"  # "Área Solicitante: " (sempre "Treinamento")
CELL_REQUESTED_BY = "G6"     # "Resp.: "
CELL_APPROVED_BY = "B7"      # "Aprovado por: "
CELLS_REQUEST_DATE = ("J6", "I7")  # as duas "Data Solicitação: "
CELL_VENUES = "B18"          # "☐ Sala de Treinamento ... ☐ Outros: "
CELL_EFFECTIVENESS = "F25"   # "☐ Sim        ☐ Não"
CELL_EQUIPMENT = "B28"       # "☐ Não        ☐ Sim - Qual?"
CELL_TIME = "H37"            # "Horário: "
CELL_INSTRUCTOR = "B38"      # "Instrutor: "
REQUESTING_AREA = "Treinamento"

# Levantamento da Necessidade: "(    ) Rótulo" vira "( X ) Rótulo".
NEED_REASON_CELLS = {
    "job_description": "B10",
    "superior_review": "F10",
    "recycling": "J10",
    "nonconformity": "B11",
    "employee_request": "F11",
    "customer_requirements": "J11",
    "audits": "B12",
    "job_change": "F12",
    "other": "B13",
}
VENUE_LABELS = {
    "training_room": "Sala de Treinamento",
    "workstation": "Posto de Serviço",
    "supplier": "Fornecedor",
    "other": "Outros:",
}
FORMAT_CELLS = {"lecture": "B22", "meeting": "E22", "notice": "H22", "training": "K22"}
AUDIENCE_CELLS = {"individual": "J25", "group": "L25"}
SUPPORT_DOCUMENT_CELLS = {
    "quality_procedures": ("B31", "Procedimentos da Qualidade"),
    "work_instruction": ("B32", "Instrução de Trabalho"),
    "quality_policy": ("B33", "Politica da Qualidade"),
    "quality_manual": ("B34", "Manual da Qualidade"),
    "other": ("B35", "Outros"),
}

LIST_FIRST_ROW = 41          # a linha 40 é o cabeçalho da lista
LIST_PAGE_ROWS = 51          # linhas por página (41 a 91 no modelo)
COLUMN_NUMBER, COLUMN_NAME, COLUMN_DEPARTMENT, COLUMN_GDL = "A", "B", "F", "H"
COLUMN_SIGNATURE = "I"
GDL_EMPTY, GDL_MARKED = "     |", "     |  X"
LIST_MERGES = (("B", "E"), ("F", "G"), ("I", "M"))

# Largura das colunas da lista: nome (B a E) e setor (F a G) crescem até caber
# o texto mais comprido. O Excel não reduz a letra em célula mesclada, então o
# jeito é dar espaço. A largura sai primeiro da assinatura (I a M, que fica com
# pelo menos MIN_SIGNATURE_WIDTH); se ainda faltar, a folha fica mais larga e a
# escala de impressão diminui na mesma proporção, para caber no A4.
NAME_COLUMNS, NAME_GROW_COLUMN = range(2, 6), 5             # B a E; cresce a E
DEPARTMENT_COLUMNS, DEPARTMENT_GROW_COLUMN = range(6, 8), 7  # F a G; cresce a G
SIGNATURE_COLUMNS = range(9, 14)                             # I a M
MIN_SIGNATURE_WIDTH = 30.0
# Estimativa em pixels por letra maiúscula (Calibri 12 no nome, 9 no setor),
# mais a margem da célula; 1 de largura do Excel = 7 pixels.
NAME_PX_PER_CHAR, DEPARTMENT_PX_PER_CHAR = 9.2, 7.0
CELL_PADDING_PX, PX_PER_WIDTH = 14, 7

# Na assinatura, no lugar da assinatura: quem não vai poder assinar.
ON_LEAVE, NIGHT_SHIFT = "AFASTADO", "NOTURNO"
NIGHT_SHIFT_WORDS = ("NOITE", "NOTURN")  # no nome do setor (NOTURNO, NOTURNA)

ALIGN_NAME = {"horizontal": "left", "vertical": "center", "indent": "1", "wrapText": None}
ALIGN_SIGNATURE = {"horizontal": "center", "vertical": "center"}

UNCHECKED, CHECKED = "☐", "☒"  # ☐ e ☒
INTEGRATION_EMPTY, INTEGRATION_MARKED = "(   )Integração", "( X )Integração"

# Valor preenchido pelo sistema: azul e em negrito, para destacar do modelo.
VALUE_RUN = (
    '<r><rPr><b/><sz val="11"/><color rgb="FF0000FF"/><rFont val="Calibri"/>'
    '<family val="2"/><scheme val="minor"/></rPr>'
    '<t xml:space="preserve">{}</t></r>'
)

WORKBOOK = "xl/workbook.xml"
WORKBOOK_RELS = "xl/_rels/workbook.xml.rels"
CONTENT_TYPES = "[Content_Types].xml"
APP_PROPS = "docProps/app.xml"
CALC_CHAIN = "xl/calcChain.xml"
STYLES = "xl/styles.xml"


class AttendanceTemplateError(Exception):
    """O modelo não existe ou não tem a estrutura esperada do Form40B."""


# --- Células -----------------------------------------------------------------

def _cell_pattern(ref):
    # Célula vazia é auto-fechada (<c r="B41" s="3"/>): o (?:/>|...) evita que
    # o .*? engula a célula seguinte.
    return re.compile(r'<c r="%s"(?:\s[^>/]*)?(?:/>|>.*?</c>)' % ref, re.S)


def _get_cell(xml, ref):
    match = _cell_pattern(ref).search(xml)
    if not match:
        raise AttendanceTemplateError(f"Célula {ref} não encontrada no modelo.")
    return match


def _replace_cell(xml, ref, new_cell):
    match = _get_cell(xml, ref)
    return xml[:match.start()] + new_cell + xml[match.end():]


def _style_attr(cell):
    style = re.search(r'\ss="(\d+)"', cell)
    return f' s="{style.group(1)}"' if style else ""


def _text(value):
    return escape(str(value).replace("\r", ""))


def _inline_cell(ref, cell, text):
    """Troca o conteúdo da célula por um texto, mantendo o estilo dela."""
    return (
        f'<c r="{ref}"{_style_attr(cell)} t="inlineStr"><is>'
        f'<t xml:space="preserve">{_text(text)}</t></is></c>'
    )


def _set_text(xml, ref, text):
    cell = _get_cell(xml, ref).group(0)
    return _replace_cell(xml, ref, _inline_cell(ref, cell, text))


def _set_number(xml, ref, number):
    cell = _get_cell(xml, ref).group(0)
    return _replace_cell(xml, ref, f'<c r="{ref}"{_style_attr(cell)}><v>{number}</v></c>')


def _append_value(xml, ref, value):
    """Acrescenta o valor (azul, negrito) depois do rótulo que já está na célula."""
    if not value:
        return xml
    cell = _get_cell(xml, ref).group(0)
    if "<is>" not in cell:
        raise AttendanceTemplateError(f"Célula {ref} deveria ter texto no modelo.")
    texts = re.findall(r"<t(?:\s[^>]*)?>(.*?)</t>", cell, re.S)
    if texts and texts[-1] and not texts[-1][-1].isspace():
        value = f" {value}"  # rótulo sem espaço no fim ("Revisão:")
    if "<r>" not in cell:
        # Texto simples (<is><t>...</t></is>) vira um trecho, para somar o valor.
        cell = re.sub(
            r"<is>\s*<t(?:\s[^>]*)?>(.*?)</t>\s*</is>",
            r'<is><r><t xml:space="preserve">\1</t></r></is>',
            cell, flags=re.S,
        )
    cell = cell.replace("</is>", VALUE_RUN.format(_text(value)) + "</is>")
    return _replace_cell(xml, ref, cell)


def _tick_box(xml, ref):
    """Marca a caixinha sozinha na célula (☐ -> ☒)."""
    cell = _get_cell(xml, ref).group(0)
    if UNCHECKED not in cell:
        raise AttendanceTemplateError(f"Caixinha não encontrada na célula {ref}.")
    return _replace_cell(xml, ref, cell.replace(UNCHECKED, CHECKED, 1))


def _cell_text(xml, ref, shared_strings):
    """Texto da célula, venha ele de sharedStrings (t="s") ou do próprio XML."""
    cell = _get_cell(xml, ref).group(0)
    if 't="s"' in cell:
        return shared_strings[int(re.search(r"<v>(\d+)</v>", cell).group(1))]
    return unescape("".join(re.findall(r"<t(?:\s[^>]*)?>(.*?)</t>", cell, re.S)))


def _mark_parentheses(xml, ref, shared_strings):
    """"(    ) Reciclagem" -> "( X ) Reciclagem", mantendo o estilo da célula."""
    text = _cell_text(xml, ref, shared_strings)
    marked, found = re.subn(r"\(\s*\)", "( X )", text, count=1)
    if not found:
        raise AttendanceTemplateError(f'"( )" não encontrado na célula {ref}.')
    return _set_text(xml, ref, marked)


def _shared_strings(parts):
    xml = parts.get("xl/sharedStrings.xml", "")
    return [
        unescape("".join(re.findall(r"<t(?:\s[^>]*)?>(.*?)</t>", item, re.S)))
        for item in re.findall(r"<si>(.*?)</si>", xml, re.S)
    ]


def _tick(xml, ref, label):
    """Marca a caixinha (☐ -> ☒) que vem antes do texto `label`."""
    cell = _get_cell(xml, ref).group(0)
    box = f"{UNCHECKED} {label}"
    if box not in cell:
        raise AttendanceTemplateError(f'"{box}" não encontrado na célula {ref}.')
    return _replace_cell(xml, ref, cell.replace(box, f"{CHECKED} {label}", 1))


# --- Cabeçalho (frente) --------------------------------------------------------

def _date_text(training):
    if not training.start_date:
        return ""
    text = training.start_date.strftime("%d/%m/%Y")
    if training.end_date and training.end_date != training.start_date:
        text += " a " + training.end_date.strftime("%d/%m/%Y")
    return text


def _time_text(training):
    times = [t.strftime("%H:%Mh") for t in (training.start_time, training.end_time) if t]
    return " - ".join(times)


def _fill_header(xml, training, shared_strings):
    xml = _append_value(xml, CELL_THEME, training.training_name)
    xml = _append_value(xml, CELL_REQUESTING_AREA, REQUESTING_AREA)
    xml = _append_value(xml, CELL_REQUESTED_BY, training.requested_by)
    xml = _append_value(xml, CELL_APPROVED_BY, training.approved_by)
    if training.request_date:
        for ref in CELLS_REQUEST_DATE:
            xml = _append_value(xml, ref, training.request_date.strftime("%d/%m/%Y"))
    xml = _fill_need_reasons(xml, training, shared_strings)
    # Objetivo curto; nos treinamentos antigos (sem objetivo) segue a Descrição.
    xml = _append_value(xml, CELL_GOAL, training.objective or training.training_description)
    xml = _fill_options(xml, training)
    xml = _append_value(xml, CELL_DATE, _date_text(training))
    xml = _append_value(xml, CELL_TIME, _time_text(training))
    xml = _append_value(xml, CELL_INSTRUCTOR, training.instructor or training.training_provider)
    return xml


def _fill_need_reasons(xml, training, shared_strings):
    reasons = training.need_reasons or []
    for code, ref in NEED_REASON_CELLS.items():
        if code in reasons:
            xml = _mark_parentheses(xml, ref, shared_strings)
    if "nonconformity" in reasons:
        xml = _append_value(xml, NEED_REASON_CELLS["nonconformity"], training.nonconformity_number)
    if "other" in reasons:
        xml = _append_value(xml, NEED_REASON_CELLS["other"], training.need_other)
    if training.is_integration:
        xml = _set_text(xml, CELL_INTEGRATION, INTEGRATION_MARKED)
    return xml


def _fill_options(xml, training):
    """Caixinhas ☐ -> ☒: local, tipo, eficácia, público, equipamentos, documentos."""
    xml = _tick(xml, CELL_LOCATION, "Externo" if training.training_location_type == "Externo" else "Interno")
    for code in training.venues or []:
        if code in VENUE_LABELS:
            xml = _tick(xml, CELL_VENUES, VENUE_LABELS[code])
    if "other" in (training.venues or []):
        xml = _append_value(xml, CELL_VENUES, training.venue_other)

    for code in training.formats or []:
        if code in FORMAT_CELLS:
            xml = _tick_box(xml, FORMAT_CELLS[code])

    xml = _tick(xml, CELL_ON_THE_JOB, "Sim" if training.is_on_the_job else "Não")
    if training.needs_effectiveness_check:
        xml = _tick(xml, CELL_EFFECTIVENESS, "Sim" if training.needs_effectiveness_check == "yes" else "Não")
    if training.audience in AUDIENCE_CELLS:
        xml = _tick_box(xml, AUDIENCE_CELLS[training.audience])

    if training.uses_equipment == "yes":
        xml = _tick(xml, CELL_EQUIPMENT, "Sim")
        xml = _append_value(xml, CELL_EQUIPMENT, training.equipment_description)
    elif training.uses_equipment == "no":
        xml = _tick(xml, CELL_EQUIPMENT, "Não")

    for code, detail in (training.support_documents or {}).items():
        if code in SUPPORT_DOCUMENT_CELLS:
            ref, label = SUPPORT_DOCUMENT_CELLS[code]
            xml = _tick(xml, ref, label)
            xml = _append_value(xml, ref, detail)
    return xml


# --- Lista de participantes (verso da frente) ------------------------------------

def _row_pattern(number):
    return re.compile(r'<row r="%d"[^>]*>.*?</row>' % number, re.S)


def _renumber_row(row_xml, old, new):
    row_xml = re.sub(r'(<row r=")%d"' % old, r'\g<1>%d"' % new, row_xml)
    return re.sub(r'(<c r="[A-Z]+)%d"' % old, r'\g<1>%d"' % new, row_xml)


def _add_list_rows(xml, total_rows):
    """Cria as páginas extras da lista (51 linhas cada), copiando o modelo."""
    template_last = LIST_FIRST_ROW + LIST_PAGE_ROWS - 1
    new_last = LIST_FIRST_ROW + total_rows - 1
    if new_last == template_last:
        return xml

    if re.search(r'<row r="(\d+)"', xml[_row_pattern(template_last).search(xml).end():]):
        raise AttendanceTemplateError("O modelo tem linhas depois da lista.")
    body = _row_pattern(template_last - 1).search(xml).group(0)
    last = _row_pattern(template_last).search(xml)

    rows = []
    for number in range(template_last + 1, new_last + 1):
        pattern, old = (last.group(0), template_last) if number == new_last else (body, template_last - 1)
        row = _renumber_row(pattern, old, number)
        row = _set_number(row, f"{COLUMN_NUMBER}{number}", number - LIST_FIRST_ROW + 1)
        rows.append(row)
    xml = xml[:last.end()] + "".join(rows) + xml[last.end():]

    merges = "".join(
        f'<mergeCell ref="{first}{n}:{end}{n}"/>'
        for n in range(template_last + 1, new_last + 1) for first, end in LIST_MERGES
    )
    xml = xml.replace("</mergeCells>", merges + "</mergeCells>")
    xml = re.sub(
        r'<mergeCells count="\d+"',
        lambda _: '<mergeCells count="%d"' % xml.count("<mergeCell "),
        xml,
    )

    breaks = "".join(
        f'<brk id="{row}" max="16383" man="1"/>'
        for row in range(template_last, new_last, LIST_PAGE_ROWS)
    )
    xml = xml.replace("</rowBreaks>", breaks + "</rowBreaks>")
    count = xml.count("<brk ")
    xml = re.sub(
        r'<rowBreaks count="\d+" manualBreakCount="\d+"',
        f'<rowBreaks count="{count}" manualBreakCount="{count}"', xml,
    )
    return re.sub(r'(<dimension ref="A1:[A-Z]+)\d+"', r'\g<1>%d"' % new_last, xml)


def _fill_participants(xml, employees):
    total_rows = max(1, math.ceil(len(employees) / LIST_PAGE_ROWS)) * LIST_PAGE_ROWS
    xml = _add_list_rows(xml, total_rows)
    for index, employee in enumerate(employees):
        row = LIST_FIRST_ROW + index
        department = employee.department.name if employee.department_id else ""
        xml = _set_text(xml, f"{COLUMN_NAME}{row}", employee.name)
        xml = _set_text(xml, f"{COLUMN_DEPARTMENT}{row}", department)
        xml = _set_text(xml, f"{COLUMN_GDL}{row}", GDL_MARKED)
    return xml, LIST_FIRST_ROW + total_rows - 1


class _Styles:
    """
    Estilos do styles.xml. derive() cria uma cópia de um estilo de célula com
    outro alinhamento (e, se pedido, fonte em negrito), sem mexer no original:
    assim funciona com qualquer modelo, sem depender de números fixos.
    """

    def __init__(self, xml):
        self.xml = xml
        self._cache = {}

    def _block(self, tag, item):
        block = re.search(r"(<%s count=\")(\d+)(\"[^>]*>)(.*?)(</%s>)" % (tag, tag), self.xml, re.S)
        items = re.findall(r"<%s(?:\s[^>]*)?/>|<%s(?:\s[^>]*)?>.*?</%s>" % (item, item, item), block.group(4), re.S)
        return block, items

    def _append(self, tag, item, new_item):
        block, items = self._block(tag, item)
        self.xml = (
            self.xml[:block.start()] + block.group(1) + str(len(items) + 1) + block.group(3)
            + block.group(4) + new_item + block.group(5) + self.xml[block.end():]
        )
        return len(items)

    def _bold_font(self, font_id):
        _, fonts = self._block("fonts", "font")
        font = fonts[font_id]
        if "<b/>" in font:
            return font_id
        font = "<font><b/></font>" if font.endswith("/>") else re.sub(r"<font([^>]*)>", r"<font\1><b/>", font, count=1)
        return self._append("fonts", "font", font)

    def derive(self, index, alignment, bold=False):
        key = (index, tuple(sorted(alignment.items())), bold)
        if key in self._cache:
            return self._cache[key]
        _, xfs = self._block("cellXfs", "xf")
        xf = xfs[index]

        current = re.search(r"<alignment([^>]*)/>", xf)
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', current.group(1))) if current else {}
        attrs.update(alignment)
        tag = "<alignment%s/>" % "".join(f' {k}="{v}"' for k, v in attrs.items() if v is not None)
        if current:
            xf = xf.replace(current.group(0), tag)
        elif xf.endswith("/>"):
            xf = xf[:-2] + ">" + tag + "</xf>"
        else:
            xf = xf.replace("</xf>", tag + "</xf>")
        if "applyAlignment" not in xf:
            xf = xf.replace("<xf ", '<xf applyAlignment="1" ', 1)

        if bold:
            font_id = int(re.search(r'fontId="(\d+)"', xf).group(1))
            xf = re.sub(r'fontId="\d+"', f'fontId="{self._bold_font(font_id)}"', xf, count=1)
            if "applyFont" not in xf:
                xf = xf.replace("<xf ", '<xf applyFont="1" ', 1)

        self._cache[key] = self._append("cellXfs", "xf", xf)
        return self._cache[key]


def _restyle(sheet, styles, ref, alignment, bold=False):
    """Troca o estilo da célula por uma cópia com outro alinhamento/negrito."""
    cell = _get_cell(sheet, ref).group(0)
    style = re.search(r'\ss="(\d+)"', cell)
    new_index = styles.derive(int(style.group(1)) if style else 0, alignment, bold)
    if style:
        new_cell = cell.replace(style.group(0), f' s="{new_index}"', 1)
    else:
        new_cell = cell.replace(f'<c r="{ref}"', f'<c r="{ref}" s="{new_index}"', 1)
    return _replace_cell(sheet, ref, new_cell)


def _list_status(employee, on_leave_ids):
    """AFASTADO, NOTURNO ou "" para a coluna da assinatura."""
    if employee.pk in on_leave_ids:
        return ON_LEAVE
    department = employee.department.name if employee.department_id else ""
    plain = unicodedata.normalize("NFKD", department).encode("ascii", "ignore").decode().upper()
    return NIGHT_SHIFT if any(word in plain for word in NIGHT_SHIFT_WORDS) else ""


def _format_list(sheet, styles, employees, on_leave_ids, last_row):
    """Nome à esquerda e AFASTADO/NOTURNO na assinatura."""
    for row in range(LIST_FIRST_ROW, last_row + 1):
        sheet = _restyle(sheet, styles, f"{COLUMN_NAME}{row}", ALIGN_NAME)
    for index, employee in enumerate(employees):
        status = _list_status(employee, on_leave_ids)
        if status:
            ref = f"{COLUMN_SIGNATURE}{LIST_FIRST_ROW + index}"
            sheet = _set_text(sheet, ref, status)
            sheet = _restyle(sheet, styles, ref, ALIGN_SIGNATURE, bold=True)
    return sheet


def _needed_width(texts, px_per_char):
    longest = max((len(text) for text in texts), default=0)
    return (longest * px_per_char + CELL_PADDING_PX) / PX_PER_WIDTH if longest else 0


def _fit_list_columns(sheet, employees):
    """Alarga nome e setor até caber o maior texto (ver NAME_COLUMNS)."""
    block = re.search(r"<cols>(.*?)</cols>", sheet, re.S)
    columns = {}
    for col in re.findall(r"<col [^>]*/>", block.group(1)):
        low, high = (int(re.search(r'\s%s="(\d+)"' % name, col).group(1)) for name in ("min", "max"))
        for number in range(low, high + 1):
            columns[number] = col

    def width(number):
        return float(re.search(r'\swidth="([\d.]+)"', columns[number]).group(1))

    def total(numbers):
        return sum(width(n) for n in numbers)

    names = [employee.name for employee in employees]
    departments = [employee.department.name for employee in employees if employee.department_id]
    name_extra = max(0.0, _needed_width(names, NAME_PX_PER_CHAR) - total(NAME_COLUMNS))
    department_extra = max(0.0, _needed_width(departments, DEPARTMENT_PX_PER_CHAR) - total(DEPARTMENT_COLUMNS))
    if not name_extra and not department_extra:
        return sheet

    width_before = total(columns)
    signature_cut = min(name_extra + department_extra, max(0.0, total(SIGNATURE_COLUMNS) - MIN_SIGNATURE_WIDTH))
    changes = {NAME_GROW_COLUMN: name_extra, DEPARTMENT_GROW_COLUMN: department_extra}
    for number in SIGNATURE_COLUMNS:
        changes[number] = -signature_cut / len(SIGNATURE_COLUMNS)
    for number, delta in changes.items():
        new_width = round(width(number) + delta, 4)
        columns[number] = re.sub(r'(\swidth=")[\d.]+"', lambda m, w=new_width: f'{m.group(1)}{w:g}"', columns[number])

    cols = "".join(
        re.sub(r'\smin="\d+"\s+max="\d+"', f' min="{n}" max="{n}"', columns[n])
        for n in sorted(columns)
    )
    sheet = sheet[:block.start()] + f"<cols>{cols}</cols>" + sheet[block.end():]

    # Folha mais larga que o modelo: diminui a escala para continuar no A4.
    width_after = total(columns)
    scale = re.search(r'(<pageSetup [^>]*\sscale=")(\d+)"', sheet)
    if scale and width_after > width_before:
        new_scale = max(10, int(int(scale.group(2)) * width_before / width_after))
        sheet = sheet[:scale.start()] + f'{scale.group(1)}{new_scale}"' + sheet[scale.end():]
    return sheet


def _shrink_wide_numbers(sheet, styles, last_row):
    """
    A coluna Nº do modelo só cabe dois dígitos: do 100 em diante o Excel
    mostraria "##". Essas células ganham uma cópia do estilo com "reduzir
    para caber" (shrinkToFit).
    """
    for row in range(LIST_FIRST_ROW + 99, last_row + 1):
        sheet = _restyle(sheet, styles, f"{COLUMN_NUMBER}{row}", {"shrinkToFit": "1"})
    return sheet


# --- Pasta de trabalho: abas, área de impressão, propriedades --------------------

def _sheet_targets(parts):
    """[(nome, r:id, caminho da parte)] na ordem das abas."""
    rels = {}
    for tag in re.findall(r"<Relationship [^>]*/>", parts[WORKBOOK_RELS]):
        rels[re.search(r'\sId="([^"]+)"', tag).group(1)] = re.search(r'\sTarget="([^"]+)"', tag).group(1)
    sheets = []
    for tag in re.findall(r"<sheet [^>]*/>", parts[WORKBOOK]):
        name = re.search(r'name="([^"]+)"', tag).group(1)
        rid = re.search(r'r:id="([^"]+)"', tag).group(1)
        target = rels[rid].lstrip("/")
        sheets.append((name, rid, target if target.startswith("xl/") else normpath(join("xl", target))))
    return sheets


def _rels_name(part):
    return join(dirname(part), "_rels", part.rsplit("/", 1)[-1] + ".rels")


def _related_parts(parts, part):
    rels = parts.get(_rels_name(part))
    if not rels:
        return []
    found = []
    for tag in re.findall(r"<Relationship [^>]*/>", rels):
        if 'TargetMode="External"' in tag:
            continue
        target = re.search(r'Target="([^"]+)"', tag).group(1)
        path = target.lstrip("/") if target.startswith("/") else normpath(join(dirname(part), target))
        found.append(path)
    return found


def _reachable(parts, roots):
    seen, stack = set(), list(roots)
    while stack:
        part = stack.pop()
        if part in seen:
            continue
        seen.add(part)
        stack.extend(_related_parts(parts, part))
    return seen


def _drop_sheets(parts, keep):
    sheets = _sheet_targets(parts)
    dropped = [(i, name, rid, path) for i, (name, rid, path) in enumerate(sheets) if name not in keep]
    if not dropped:
        return parts
    kept_paths = [path for name, _, path in sheets if name in keep]

    workbook = parts[WORKBOOK]
    rels = parts[WORKBOOK_RELS]
    for _, name, rid, _ in dropped:
        workbook = re.sub(r'<sheet [^>]*r:id="%s"[^>]*/>' % re.escape(rid), "", workbook)
        rels = re.sub(r'<Relationship [^>]*Id="%s"[^>]*/>' % re.escape(rid), "", rels)
        workbook = re.sub(
            r"<definedName [^>]*>[^<]*'?%s'?![^<]*</definedName>" % re.escape(name), "", workbook
        )
    # localSheetId é a posição da aba: as que ficam são renumeradas (VERSO
    # sozinho passa de 1 para 0) e os nomes das que saem são apagados.
    new_index = {old: new for new, old in enumerate(
        i for i, (name, _, _) in enumerate(sheets) if name in keep
    )}

    def renumber(match):
        old = int(match.group(2))
        if old not in new_index:
            return ""
        return match.group(0).replace(f'localSheetId="{old}"', f'localSheetId="{new_index[old]}"', 1)

    workbook = re.sub(
        r'<definedName ([^>]*)localSheetId="(\d+)"[^>]*>.*?</definedName>', renumber, workbook, flags=re.S
    )
    workbook = re.sub(r'\s(activeTab|firstSheet)="\d+"', "", workbook)
    workbook = re.sub(r"<definedNames>\s*</definedNames>", "", workbook)

    # calcChain cita células das abas removidas; o Excel o recria sozinho.
    if CALC_CHAIN in parts:
        rels = re.sub(r'<Relationship [^>]*Target="[^"]*calcChain\.xml"[^>]*/>', "", rels)
    parts[WORKBOOK], parts[WORKBOOK_RELS] = workbook, rels

    still_used = _reachable(parts, kept_paths + [WORKBOOK])
    to_remove = _reachable(parts, [path for *_, path in dropped]) - still_used
    if CALC_CHAIN in parts:
        to_remove.add(CALC_CHAIN)
    for part in to_remove:
        parts.pop(part, None)
        parts.pop(_rels_name(part), None)
        parts[CONTENT_TYPES] = re.sub(
            r'<Override [^>]*PartName="/%s"[^>]*/>' % re.escape(part), "", parts[CONTENT_TYPES]
        )
    return parts


def _update_app_props(parts):
    """Lista de abas e intervalos nomeados em docProps/app.xml (Propriedades do arquivo)."""
    app = parts.get(APP_PROPS)
    if app is None:
        return parts
    sheets = [name for name, *_ in _sheet_targets(parts)]
    print_areas = [
        f"{sheets[int(i)]}!Print_Area"
        for i in re.findall(r'<definedName name="_xlnm.Print_Area" localSheetId="(\d+)"', parts[WORKBOOK])
    ]
    titles = sheets + print_areas
    counts = iter([len(sheets), len(print_areas)])
    app = re.sub(r"(<vt:i4>)\d+(</vt:i4>)", lambda m: f"{m.group(1)}{next(counts, 0)}{m.group(2)}", app)
    entries = "".join(f"<vt:lpstr>{escape(t)}</vt:lpstr>" for t in titles)
    app = re.sub(
        r"<TitlesOfParts>.*?</TitlesOfParts>",
        f'<TitlesOfParts><vt:vector size="{len(titles)}" baseType="lpstr">{entries}</vt:vector></TitlesOfParts>',
        app, flags=re.S,
    )
    parts[APP_PROPS] = app
    return parts


def _extend_print_area(workbook, last_row):
    return re.sub(
        r'(<definedName name="_xlnm.Print_Area" localSheetId="0">[^<]*\$)(\d+)(</definedName>)',
        lambda m: f"{m.group(1)}{max(int(m.group(2)), last_row)}{m.group(3)}",
        workbook,
    )


# --- Entrada -----------------------------------------------------------------

def _load_template(template_path):
    path = template_path or settings.ATTENDANCE_TEMPLATE_PATH
    try:
        with zipfile.ZipFile(path) as source:
            infos = source.infolist()
            original = {info.filename: source.read(info.filename) for info in infos}
    except (OSError, zipfile.BadZipFile) as error:
        raise AttendanceTemplateError(f"Modelo da lista de presença indisponível: {path}") from error

    # XML vira texto para editar; imagens e outros binários ficam como estão.
    parts = {
        name: data.decode("utf-8") if name.endswith((".xml", ".rels")) else data
        for name, data in original.items()
    }
    return infos, parts


def _sheet_path(parts, sheet_name):
    path = next((p for name, _, p in _sheet_targets(parts) if name == sheet_name), None)
    if path is None:
        raise AttendanceTemplateError(f'Aba "{sheet_name}" não encontrada no modelo.')
    return path


def _save(infos, parts, keep):
    """Deixa só as abas de `keep` e monta o .xlsx, na ordem original do modelo."""
    parts = _update_app_props(_drop_sheets(parts, keep))
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as target:
        for info in infos:
            if info.filename not in parts:
                continue
            data = parts[info.filename]
            if isinstance(data, str):
                data = data.encode("utf-8")
            target.writestr(info, data, compress_type=info.compress_type)
    return output.getvalue()


def _on_leave_ids(training, employees):
    """Quem está afastado no dia do treinamento (sem data: no dia do download)."""
    reference = training.start_date or timezone.localdate()
    return set(
        Occurrence.objects.filter(Employee.active_leave_q(reference), employee__in=employees)
        .values_list("employee_id", flat=True)
    )


def build_attendance_sheet(training, template_path=None):
    """Lista de presença (aba FRENTE) preenchida com os dados do treinamento."""
    infos, parts = _load_template(template_path)
    front = _sheet_path(parts, FRONT_SHEET)

    employees = list(
        training.scheduled_employees.select_related("department").order_by("name")
    )
    sheet = _fill_header(parts[front], training, _shared_strings(parts))
    sheet, last_row = _fill_participants(sheet, employees)

    styles = _Styles(parts[STYLES])
    sheet = _format_list(sheet, styles, employees, _on_leave_ids(training, employees), last_row)
    sheet = _shrink_wide_numbers(sheet, styles, last_row)
    parts[front], parts[STYLES] = _fit_list_columns(sheet, employees), styles.xml
    parts[WORKBOOK] = _extend_print_area(parts[WORKBOOK], last_row)
    return _save(infos, parts, {FRONT_SHEET})


def build_on_the_job_sheet(template_path=None):
    """Ficha do On The Job (aba VERSO), em branco: é preenchida no posto de trabalho."""
    infos, parts = _load_template(template_path)
    _sheet_path(parts, BACK_SHEET)
    return _save(infos, parts, {BACK_SHEET})
