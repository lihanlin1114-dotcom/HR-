from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass
class EducationEntry:
    school: str
    major: str
    degree: str
    start: str
    end: str


@dataclass
class WorkExperienceEntry:
    company: str
    role: str
    period: str = ""


@dataclass
class Resume:
    file_path: Path
    file_name: str
    text: str
    name: str
    gender: str
    age: str
    education: str
    school: str
    major: str
    graduation_time: str
    work_years: str
    recent_company: str
    expected_salary: str
    expected_city: str
    education_type: str
    bachelor_school: str
    master_school: str
    bachelor_major: str
    master_major: str
    onboard_time: str
    internship_duration: str
    education_entries: list[EducationEntry]
    current_location: str = "待确认"
    school_location: str = "待确认"
    overtime_acceptance: str = "待确认"
    work_experiences: list[WorkExperienceEntry] | None = None
    employment_status: str = ""
    leave_reason: str = ""
    current_salary: str = ""
    cantonese: str = ""
    onsite_experience: str = ""


def _normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_text(file_path: Path) -> str:
    suffix = file_path.suffix.lower()
    if suffix == ".pdf":
        return _extract_pdf_text(file_path)
    if suffix == ".docx":
        return _extract_docx_text(file_path)
    if suffix == ".txt":
        return _extract_txt_text(file_path)
    raise ValueError(f"不支持的简历格式：{file_path.suffix}")


def _extract_pdf_text(file_path: Path) -> str:
    try:
        import fitz
    except ImportError as exc:
        raise RuntimeError("缺少 PyMuPDF，请运行 pip install -r requirements.txt") from exc

    chunks = []
    with fitz.open(file_path) as document:
        for page in document:
            chunks.append(page.get_text("text"))
    return _normalize_text("\n".join(chunks))


def _extract_docx_text(file_path: Path) -> str:
    try:
        from docx import Document
    except ImportError as exc:
        raise RuntimeError("缺少 python-docx，请运行 pip install -r requirements.txt") from exc

    document = Document(file_path)
    chunks = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            chunks.append(" ".join(cell.text for cell in row.cells))
    return _normalize_text("\n".join(chunks))


def _extract_txt_text(file_path: Path) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return _normalize_text(file_path.read_text(encoding=encoding))
        except UnicodeDecodeError:
            continue
    return _normalize_text(file_path.read_text(encoding="utf-8", errors="ignore"))


def _first_match(text: str, patterns: list[str], default: str = "待确认") -> str:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I | re.M)
        if match:
            value = next((g for g in match.groups() if g), "")
            value = re.sub(r"\s+", " ", value).strip(" ：:，,;；|")
            if value:
                return value
    return default


INVALID_NAME_VALUES = {
    "个人简历",
    "简历",
    "求职简历",
    "基本信息",
    "个人信息",
    "个人总结",
    "工作经历",
    "项目经历",
    "教育背景",
    "求职意向",
    "个人优势",
    "测试技能",
    "相关技能",
    "联系方式",
    "联系电话",
    "联系邮箱",
    "手机号码",
    "上海",
    "北京",
    "深圳",
    "广州",
    "杭州",
    "南京",
    "武汉",
    "成都",
    "长沙",
    "天津",
    "重庆",
    "苏州",
    "面议",
    "随时到岗",
}


INVALID_NAME_TOKENS = [
    "经验",
    "经历",
    "背景",
    "信息",
    "电话",
    "邮箱",
    "手机",
    "岗位",
    "职位",
    "薪资",
    "城市",
    "到岗",
    "技能",
    "优势",
    "项目",
    "教育",
    "求职",
    "工作",
    "公司",
    "测试",
]


def _looks_like_person_name(value: str) -> bool:
    value = re.sub(r"\s+", "", str(value or "")).strip(" ：:，,;；|")
    if not re.fullmatch(r"[\u4e00-\u9fa5]{2,4}", value):
        return False
    if value in INVALID_NAME_VALUES:
        return False
    return not any(token in value for token in INVALID_NAME_TOKENS)


def _extract_name(text: str, file_path: Path) -> str:
    head = text[:500]
    name = _first_match(
        head,
        [
            r"姓名\s*[:：]\s*([\u4e00-\u9fa5]{2,4})",
            r"候选人\s*[:：]\s*([\u4e00-\u9fa5]{2,4})",
            r"([\u4e00-\u9fa5]{2,4})\s*[|｜/]\s*(?:男|女)",
            r"([\u4e00-\u9fa5]{2,4})\s+(?:男|女)\s+",
        ],
        default="",
    )
    if _looks_like_person_name(name):
        return name

    filename_name = _extract_name_from_filename(file_path)
    if filename_name:
        return filename_name

    for line in head.splitlines()[:8]:
        line = line.strip()
        if _looks_like_person_name(line):
            return line

    return "待确认"


def _extract_name_from_filename(file_path: Path) -> str:
    stem = file_path.stem
    candidates = [
        r"】\s*([\u4e00-\u9fa5]{2,4})(?:先生|女士)?(?:[（(](?:男|女)[）)])?(?:\s|$)",
        r"[\]_ -]([\u4e00-\u9fa5]{2,4})(?:先生|女士)?(?:[（(](?:男|女)[）)])?\s*(?:\d+年|应届生|\.|$)",
    ]
    stop_words = {"上海", "北京", "长沙", "深圳", "广州", "简历", "个人信", "联系电话"}
    for pattern in candidates:
        match = re.search(pattern, stem)
        if not match:
            continue
        value = match.group(1).strip()
        if value == "求职者":
            return value
        if value not in stop_words and _looks_like_person_name(value):
            return value
    return ""


def _extract_gender_from_filename(file_path: Path) -> str:
    stem = file_path.stem
    match = re.search(r"[（(](男|女)[）)]", stem)
    if match:
        return match.group(1)
    if re.search(r"先生(?:\s|$)", stem):
        return "男"
    if re.search(r"女士(?:\s|$)", stem):
        return "女"
    return ""


def _extract_gender(text: str, file_path: Path | None = None) -> str:
    head = text[:800]
    value = _first_match(head, [r"性别\s*[:：]\s*(男|女)", r"\b(男|女)\b"], default="")
    if value in {"男", "女"}:
        return value
    if file_path is not None:
        filename_gender = _extract_gender_from_filename(file_path)
        if filename_gender:
            return filename_gender
    return "待确认"


def _extract_education(text: str) -> str:
    label_value = _first_match(
        text,
        [
            r"(?:最高学历|学历)\s*[:：]\s*([^\n，,；; ]{2,12})",
            r"(?:^|[\s|｜/])((?:博士|硕士|研究生|本科|学士|大专|专科|高职|中专|高中))(?:$|[\s|｜/])",
        ],
        default="",
    )
    if label_value:
        for item in ["博士", "硕士", "研究生", "本科", "学士", "大专", "专科", "高职", "中专", "高中"]:
            if item in label_value:
                return "本科" if item == "学士" else item
        return label_value
    return "待确认"


def _extract_education_type(text: str) -> str:
    if re.search(r"非全日制|成人|自考|函授|网络教育", text):
        return "非全日制"
    if "专升本" in text:
        return "专升本"
    if re.search(r"全日制.*统招|统招.*全日制|全日制本科|工学学士\(全日制本科\)", text):
        return "全日制统招"
    return "待确认"


def _extract_school(text: str) -> str:
    value = _first_match(
        text,
        [
            r"(?:毕业院校|学校|院校)\s*[:：]\s*([^\n，,；;]{2,30})",
            r"([\u4e00-\u9fa5A-Za-z0-9（）()]{2,30}(?:大学|学院|学校))",
        ],
    )
    return value


def _normalize_year_month(value: str) -> str:
    if not value:
        return ""
    value = value.replace("年", ".").replace("月", "")
    value = value.replace("/", ".").replace("-", ".")
    value = re.sub(r"\s+", "", value)
    match = re.search(r"(20\d{2})(?:\.(\d{1,2}))?", value)
    if not match:
        return value
    year = match.group(1)
    month = match.group(2)
    return f"{year}.{int(month):02d}" if month else year


def _clean_line(line: str) -> str:
    line = re.sub(r"\s+", " ", line)
    return line.strip(" ：:，,；;|/·•\uf06c")


def _parse_date_range(line: str) -> tuple[str, str] | None:
    pattern = (
        r"(20\d{2})\s*[./年]?\s*(\d{1,2})?\s*月?\s*"
        r"[-–—至到]+\s*"
        r"(?:(20\d{2})\s*[./年]?\s*(\d{1,2})?\s*月?|至今|今)"
    )
    match = re.search(pattern, line)
    if not match:
        return None
    start = _normalize_year_month(".".join([x for x in [match.group(1), match.group(2)] if x]))
    if match.group(3):
        end = _normalize_year_month(".".join([x for x in [match.group(3), match.group(4)] if x]))
    else:
        end = "至今"
    return start, end


def _degree_from_text(text: str) -> str:
    for item in ["博士", "硕士", "研究生", "本科", "学士", "大专", "专科", "高职"]:
        if item in text:
            return "本科" if item == "学士" else item
    return ""


def _extract_education_entries(text: str) -> list[EducationEntry]:
    lines = [_clean_line(line) for line in text.splitlines()]
    lines = [line for line in lines if line]
    entries: list[EducationEntry] = []
    school_pattern = re.compile(r"([\u4e00-\u9fa5A-Za-z0-9（）()]{2,40}(?:大学|学院|学校))")

    for idx, line in enumerate(lines):
        school_match = school_pattern.search(line)
        if not school_match:
            continue
        school = school_match.group(1)
        prev_line = lines[idx - 1] if idx > 0 else ""
        if any(token in prev_line for token in ["课程项目", "交换", "交流", "访学"]) and not _degree_from_text(line):
            continue
        window = " ".join(lines[idx : min(len(lines), idx + 5)])
        degree = _degree_from_text(" ".join(lines[max(0, idx - 1) : min(len(lines), idx + 3)]))
        date_range = None
        for candidate in lines[idx : min(len(lines), idx + 5)]:
            date_range = _parse_date_range(candidate)
            if date_range:
                break
        major = ""
        for candidate in lines[idx : min(len(lines), idx + 5)]:
            if "|" in candidate and _degree_from_text(candidate):
                major = candidate.split("|")[0].strip()
                break
            m = re.search(r"([\u4e00-\u9fa5A-Za-z0-9+（）()]{2,30})(?:专业|本科|硕士|专硕|学士)", candidate)
            if m and school not in candidate:
                major = m.group(1).strip()
                break
        if not degree and "专硕" in window:
            degree = "硕士"
        if school and (degree or date_range):
            start, end = date_range if date_range else ("", "")
            entry = EducationEntry(
                school=school,
                major=major or "待确认",
                degree=degree or "待确认",
                start=start,
                end=end,
            )
            if not any(e.school == entry.school and e.degree == entry.degree and e.end == entry.end for e in entries):
                entries.append(entry)
    return entries


def _highest_education(entries: list[EducationEntry], text: str) -> str:
    rank = {"高职": 1, "专科": 1, "大专": 1, "本科": 2, "研究生": 3, "硕士": 3, "博士": 4}
    best = ""
    best_rank = 0
    for entry in entries:
        degree = entry.degree
        if degree in rank and rank[degree] > best_rank:
            best = "硕士" if degree == "研究生" else degree
            best_rank = rank[degree]
    return best or _extract_education(text)


def _entry_by_degree(entries: list[EducationEntry], degrees: set[str]) -> EducationEntry | None:
    if degrees == {"本科"}:
        for entry in reversed(entries):
            if entry.degree in degrees:
                return entry
    for entry in entries:
        if entry.degree in degrees:
            return entry
    return None


def _extract_graduation_time(text: str, entries: list[EducationEntry]) -> str:
    highest = _entry_by_degree(entries, {"博士"}) or _entry_by_degree(entries, {"硕士", "研究生"}) or _entry_by_degree(entries, {"本科"})
    if highest and highest.end and highest.end != "至今":
        return highest.end
    direct = _first_match(
        text,
        [
            r"(?:毕业时间|毕业年份)\s*[:：]\s*([0-9]{4}(?:年|届)?(?:[0-9]{1,2}月)?)",
            r"([0-9]{4})\s*届",
            r"([0-9]{4})\s*年\s*毕业",
        ],
    )
    return direct


def _extract_onboard_time(text: str) -> str:
    return _first_match(
        text,
        [
            r"(可立即到岗|立即到岗|随时到岗)",
            r"(?:到岗时间|最快到岗)\s*[:：]?\s*([^\n，,；;]{2,20})",
        ],
    )


def _extract_internship_duration(text: str) -> str:
    value = _first_match(
        text,
        [
            r"(可\s*6\s*个?月以上)",
            r"(?:实习时长|实习周期|可实习)\s*[:：]?\s*([^\n，,；;]{2,30})",
            r"(?:可连续|可)?实习\s*([0-9]+\s*[-至到~～]\s*[0-9]+\s*个?月)",
            r"(至少\s*6\s*个?月)",
            r"(实习\s*1\s*年)",
        ],
    )
    compact = re.sub(r"\s+", "", value)
    if re.fullmatch(r"\d+", compact):
        return f"{compact}个月"
    if re.fullmatch(r"\d+[-至到~～]\d+", compact):
        return f"{compact}个月"
    return value


def _clean_location_value(value: str) -> str:
    value = re.split(
        r"毕业(?:时间|年份)|到岗(?:时间)?|求职意向|联系电话|手机|邮箱|专业|学历",
        str(value or ""),
        maxsplit=1,
    )[0]
    value = re.sub(r"\s+", "", value).strip(" ：:，,；;|/-")
    if not value or value == "待确认" or len(value) > 16:
        return "待确认"
    return value


def _extract_current_location(text: str) -> str:
    value = _first_match(
        text,
        [
            r"(?:现居地|现居住地|居住地|现居城市|当前城市|所在地)\s*[:：]?\s*([^\n，,；;|]{1,30})",
            r"(?:籍贯|户籍所在地|户籍)\s*[:：]?\s*([^\n，,；;|]{1,30})",
        ],
    )
    return _clean_location_value(value)


def _extract_school_location(text: str) -> str:
    value = _first_match(
        text,
        [
            r"(?:学校所在地|院校所在地|学校城市|就读城市)\s*[:：]?\s*([^\n，,；;|]{1,30})",
        ],
    )
    return _clean_location_value(value)


def _extract_overtime_acceptance(text: str) -> str:
    negative = re.search(r"(?:不接受|不能接受|无法接受|不可接受)\s*加班", text, flags=re.I)
    if negative:
        return "否"
    labeled = re.search(
        r"(?:是否|能否|可否)?\s*接受加班\s*[:：]?\s*(是|否|可以|可接受|接受|不接受|不能)",
        text,
        flags=re.I,
    )
    if labeled:
        return "否" if labeled.group(1) in {"否", "不接受", "不能"} else "是"
    if re.search(r"(?:可接受|可以接受|能接受|接受)\s*加班", text, flags=re.I):
        return "是"
    return "待确认"


def _extract_recent_company(text: str) -> str:
    value = _first_match(
        text,
        [
            r"(?:当前公司|最近公司|所在公司|任职公司|公司名称)\s*[:：]\s*([^\n，,；;]{2,40})",
            r"([\u4e00-\u9fa5A-Za-z0-9（）()]{2,40}(?:有限公司|集团|科技|软件|信息|网络))",
        ],
    )
    return value


ROLE_PATTERN = re.compile(
    r"(?:测试经理|软件测试组长|测试组长|高级测试工程师|软件测试工程师|测试开发工程师|测试工程师|"
    r"App测试工程师|APP测试工程师|项目经理|交付经理|全栈工程师|前端开发工程师|"
    r"后端开发工程师|Java开发工程师|开发工程师|前端开发|后端开发|软件测试|测试开发|测试)",
    flags=re.I,
)
PERIOD_PATTERN = re.compile(
    r"(?P<period>(?:19|20)\d{2}(?:[./-]\d{1,2})?\s*(?:-|—|–|~|至)\s*"
    r"(?:(?:19|20)\d{2}(?:[./-]\d{1,2})?|至今|现在|今))",
    flags=re.I,
)
COMPANY_SIGNALS = ("有限公司", "股份有限公司", "集团", "公司")
SECTION_TITLES = {
    "工作经历",
    "工作经验",
    "项目经历",
    "项目经验",
    "教育经历",
    "教育背景",
    "专业技能",
    "技能特长",
    "技术特长",
    "自我评价",
    "个人评价",
}


def _work_lines(text: str) -> list[str]:
    return [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]


def _looks_like_role(value: str) -> bool:
    text = str(value or "").strip()
    return bool(
        text
        and len(text) <= 50
        and ROLE_PATTERN.search(text)
        and not re.search(r"[，,。；;：:]", text)
        and not text.startswith(("●", "•", "·"))
    )


def _looks_like_company(value: str, *, inside_work_section: bool = False) -> bool:
    text = str(value or "").strip(" ：:|｜·-")
    if not text or len(text) < 2 or len(text) > 55:
        return False
    if text in SECTION_TITLES or PERIOD_PATTERN.fullmatch(text) or _looks_like_role(text):
        return False
    if any(token in text for token in ["公司介绍", "项目背景", "主要职责", "工作内容", "求职意向"]):
        return False
    if text.endswith(COMPANY_SIGNALS):
        return True
    return bool(
        inside_work_section
        and len(text) <= 30
        and re.fullmatch(r"[\u4e00-\u9fa5A-Za-z0-9（）()]+", text)
        and not any(token in text for token in ["项目", "负责", "测试", "开发", "工作", "技能", "内容", "经验", "方面"])
    )


def _period_sort_value(period: str) -> int:
    if re.search(r"至今|现在|今", period):
        return 999999
    values = re.findall(r"((?:19|20)\d{2})(?:[./-](\d{1,2}))?", period)
    if not values:
        return 0
    return max(int(year) * 100 + int(month or 0) for year, month in values)


def _extract_role(value: str) -> str:
    matches = ROLE_PATTERN.findall(str(value or ""))
    return matches[-1].strip() if matches else ""


def _extract_work_experiences(text: str) -> list[WorkExperienceEntry]:
    lines = _work_lines(text)
    candidates: list[tuple[int, WorkExperienceEntry]] = []
    in_work_section = False

    def add(company: str, role: str, period: str, order: int) -> None:
        company = company.strip(" ：:|｜·-")
        role = role.strip(" ：:|｜·-")
        if not company or not role:
            return
        candidates.append((order, WorkExperienceEntry(company=company, role=role, period=period.strip())))

    for index, line in enumerate(lines):
        normalized_title = line.rstrip("：:")
        if normalized_title in {"工作经历", "工作经验"}:
            in_work_section = True
            continue
        if in_work_section and normalized_title in SECTION_TITLES - {"工作经历", "工作经验"}:
            in_work_section = False

        same_line_period = PERIOD_PATTERN.search(line)
        if same_line_period:
            remainder = (line[: same_line_period.start()] + " " + line[same_line_period.end() :]).strip()
            parts = [part.strip() for part in re.split(r"\s*[|｜·]\s*|\s{2,}", remainder) if part.strip()]
            role = _extract_role(remainder)
            company = next((part for part in parts if _looks_like_company(part, inside_work_section=in_work_section)), "")
            if company and role:
                add(company, role, same_line_period.group("period"), index)
            elif company and index + 1 < len(lines) and _looks_like_role(lines[index + 1]):
                add(company, _extract_role(lines[index + 1]), same_line_period.group("period"), index)

        if index + 1 >= len(lines) or not _looks_like_company(line, inside_work_section=in_work_section):
            continue
        next_line = lines[index + 1]
        if not _looks_like_role(next_line):
            previous_role = next(
                (_extract_role(lines[previous]) for previous in range(index - 1, max(-1, index - 4), -1) if _looks_like_role(lines[previous])),
                "",
            )
            if previous_role:
                previous_period = next(
                    (
                        match.group("period")
                        for previous in range(index - 1, max(-1, index - 5), -1)
                        if (match := PERIOD_PATTERN.search(lines[previous]))
                    ),
                    "",
                )
                add(line, previous_role, previous_period, index)
            continue
        period = ""
        if index + 2 < len(lines):
            match = PERIOD_PATTERN.search(lines[index + 2])
            if match:
                period = match.group("period")
        if not period and index > 0:
            match = PERIOD_PATTERN.search(lines[index - 1])
            if match:
                period = match.group("period")
        add(line, _extract_role(next_line), period, index)

    if not candidates:
        marker = next((idx for idx, value in enumerate(lines) if value.rstrip("：:") in {"工作经历", "工作经验"}), None)
        if marker is not None:
            companies = [
                value
                for value in lines[marker + 1 : marker + 7]
                if _looks_like_company(value, inside_work_section=True)
            ]
            common_role = next(
                (_extract_role(value) for value in lines if "求职意向" in value and _extract_role(value)),
                "",
            )
            periods = [match.group("period") for value in lines[:80] if (match := PERIOD_PATTERN.search(value))]
            for offset, company in enumerate(companies[:2]):
                add(company, common_role, periods[offset] if offset < len(periods) else "", marker + offset + 1)

    candidates.sort(key=lambda item: (_period_sort_value(item[1].period), -item[0]), reverse=True)
    unique: list[tuple[int, WorkExperienceEntry]] = []
    seen: set[tuple[str, str]] = set()
    for order, entry in candidates:
        key = (entry.company.lower(), entry.role.lower())
        if key in seen:
            continue
        seen.add(key)
        unique.append((order, entry))
    return [entry for _, entry in unique[:2]]


def _extract_optional_field(text: str, labels: list[str], max_chars: int = 48) -> str:
    for label in labels:
        match = re.search(
            rf"{re.escape(label)}\s*[:：]?\s*([^\n，,；;。|]{{1,{max_chars}}})",
            text,
            flags=re.I,
        )
        if match:
            value = match.group(1).strip(" ：:，,；;。")
            if value and value != "待确认":
                return value
    return ""


def _extract_employment_status(text: str) -> str:
    labeled = re.search(
        r"(?:求职状态|当前状态|目前状态|在职状态|离职状态)\s*[:：]?\s*(在职|离职|已离职|待业)",
        text,
        flags=re.I,
    )
    if labeled:
        return "离职" if labeled.group(1) in {"离职", "已离职", "待业"} else "在职"
    if re.search(r"已离职|目前离职|离职待业|已不在职", text):
        return "离职"
    if re.search(r"目前在职|仍在职", text):
        return "在职"
    return ""


def _extract_cantonese(text: str) -> str:
    if re.search(r"(?:不会|不懂|不能|无法)(?:说|使用)?(?:粤语|广东话)", text, flags=re.I):
        return "不会"
    labeled = re.search(r"(?:粤语|广东话)(?:水平|情况|能力)?\s*[:：]\s*([^\n，,；;。|]{1,18})", text, flags=re.I)
    if labeled:
        return labeled.group(1).strip()
    for pattern, value in [
        (r"(?:粤语|广东话).{0,5}(?:母语|流利)", "流利"),
        (r"(?:熟练|精通).{0,4}(?:粤语|广东话)", "熟练"),
        (r"(?:会说|会讲|可使用|能说)(?:粤语|广东话)", "会"),
    ]:
        if re.search(pattern, text, flags=re.I):
            return value
    return ""


def _extract_onsite_experience(text: str) -> str:
    if re.search(r"(?:无|没有|不具备)驻场(?:项目)?经历", text):
        return "无"
    if re.search(r"有.{0,4}驻场(?:项目)?经历|驻场经历|客户现场工作|长期驻场", text):
        location = re.search(r"驻场.{0,8}?(东莞|深圳|武汉|上海|广州|北京)", text)
        return f"有（{location.group(1)}）" if location else "有"
    return ""


def parse_resume(file_path: Path) -> Resume:
    text = extract_text(file_path)
    entries = _extract_education_entries(text)
    bachelor = _entry_by_degree(entries, {"本科"})
    master = _entry_by_degree(entries, {"硕士", "研究生"})
    return Resume(
        file_path=file_path,
        file_name=file_path.name,
        text=text,
        name=_extract_name(text, file_path),
        gender=_extract_gender(text, file_path),
        age=_first_match(text[:1200], [r"年龄\s*[:：]?\s*(\d{2})", r"(\d{2})\s*岁"]),
        education=_highest_education(entries, text),
        school=(master.school if master else bachelor.school if bachelor else _extract_school(text)),
        major=(master.major if master and master.major != "待确认" else bachelor.major if bachelor and bachelor.major != "待确认" else _first_match(text, [r"专业\s*[:：]\s*([^\n，,；;]{2,30})"])),
        graduation_time=_extract_graduation_time(text, entries),
        work_years=_first_match(
            text,
            [
                r"(?:工作年限|工作经验)\s*[:：]\s*([0-9]+(?:\.[0-9]+)?\s*年)",
                r"([0-9]+(?:\.[0-9]+)?\s*年(?:以上)?(?:Java|测试|开发|项目|交付|工作)?经验)",
            ],
        ),
        recent_company=_extract_recent_company(text),
        expected_salary=_first_match(
            text,
            [
                r"(?:期望薪资|期望月薪|薪资期望)\s*[:：]\s*([^\n，,；;]{2,30})",
                r"([0-9]{1,3}\s*[kK]-[0-9]{1,3}\s*[kK])",
            ],
        ),
        expected_city=_first_match(text, [r"(?:期望城市|期望地点|工作城市)\s*[:：]\s*([^\n，,；;]{2,20})"]),
        education_type=_extract_education_type(text),
        bachelor_school=bachelor.school if bachelor else "待确认",
        master_school=master.school if master else "待确认",
        bachelor_major=bachelor.major if bachelor else "待确认",
        master_major=master.major if master else "待确认",
        onboard_time=_extract_onboard_time(text),
        internship_duration=_extract_internship_duration(text),
        education_entries=entries,
        current_location=_extract_current_location(text),
        school_location=_extract_school_location(text),
        overtime_acceptance=_extract_overtime_acceptance(text),
        work_experiences=_extract_work_experiences(text),
        employment_status=_extract_employment_status(text),
        leave_reason=_extract_optional_field(text, ["离职原因", "离职理由", "离职因素", "离职说明"]),
        current_salary=_extract_optional_field(text, ["目前薪资", "当前薪资", "现在薪资", "现薪", "目前月薪", "当前月薪"]),
        cantonese=_extract_cantonese(text),
        onsite_experience=_extract_onsite_experience(text),
    )
