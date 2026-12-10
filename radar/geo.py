"""Определение страны/региона ремоута, детекция русскоязычных авторов и автогенерация запросов."""

from __future__ import annotations

import re
from typing import Any

CYRILLIC_CHAR_RE = re.compile(r"[а-яёА-ЯЁ]")

# Типичные суффиксы славянских/СНГ фамилий и транслитерированные имена в LinkedIn
CIS_SURNAME_RE = re.compile(
    r"\b[a-z]{2,}(?:ov|ova|ev|eva|in|ina|yn|yna|sky|skaya|skiy|ska|ski|ko|enko|uk|yuk|chuk|"
    r"ik|chik|vich|ich|ets|ak|yak|ykh|ikh|skikh|un|ash|idze|shvili|yan|ian|enko|senka|anka)\b",
    re.IGNORECASE,
)

CIS_GIVEN_NAMES = {
    "aleksandr", "alexander", "aleksandra", "alexandra", "alexey", "aleksei", "aleksey", "alina",
    "alla", "anatolii", "anatoly", "anastasia", "anastasiia", "andrei", "andrey", "andrii", "anna",
    "anton", "arkady", "armen", "arsen", "artem", "artyom", "bogdan", "boris", "daniil", "danila",
    "daria", "darya", "denis", "denys", "dmitrii", "dmitriy", "dmitry", "dzmitry", "egor",
    "ekaterina", "elena", "evgenia", "evgeniia", "evgenii", "evgeniy", "evgeny", "fedor", "fyodor",
    "gennady", "georgii", "georgy", "gleb", "grigorii", "grigory", "igor", "ihor", "ilgiz", "ilya",
    "ilia", "irina", "iryna", "ivan", "karina", "kateryna", "kirill", "konstantin", "ksenia",
    "kseniia", "leonid", "lev", "maksim", "maxim", "margarita", "maria", "mariia", "marina",
    "mikhail", "mykhailo", "mykola", "natalia", "natali", "nataliia", "nataliya", "nazar", "nikita",
    "nikolai", "nikolay", "oksana", "oxana", "oleg", "oleksandr", "oleksii", "olga", "olha",
    "pavel", "pavlo", "polina", "roman", "ruslan", "sergei", "sergey", "serhii", "siarhei",
    "sofia", "stanislav", "stepan", "svetlana", "svitlana", "taras", "tatiana", "tatyana",
    "tetiana", "tigran", "timofey", "timur", "uladzislau", "vadim", "valentin", "valentina",
    "valeria", "valeriia", "valerii", "valery", "vasilii", "vasily", "vera", "veronika",
    "victoria", "viktoria", "viktoriia", "vitalii", "vitaly", "vlad", "vladimir", "vladislav",
    "volodymyr", "vyacheslav", "yana", "yaroslav", "yulia", "yuliia", "yuliya", "yuliana",
    "yuri", "yurii", "yury", "rastsislau", "rostislav", "aliaksandr", "aliaksei", "yauheni",
}

# Компании и вузы СНГ (без голого «Telegram: @...», чтобы не помечать спам-рекрутеров из Камбоджи/Азии как СНГ-авторов)
CIS_ECOSYSTEM_RE = re.compile(
    r"(\byandex\b|\bsber\b|\bt-bank\b|\btinkoff\b|\bavito\b|\bozon\b|\bvk\b|\bskyeng\b|"
    r"\bkaspi\b|\bindrive\b|\bkolesa\b|\bwargaming\b|\bjet\s*brains\b|\bmipt\b|\bmgu\b|"
    r"\bitmo\b|\bhse\b|\bbaumanka\b|\bskoltech\b|в\s+тг\s+@|пишите\s+в\s+тг|"
    r"яндекс|сбер|тинькофф|т-банк|авито|озон|мгу|мфти|вшэ|итмо)",
    re.IGNORECASE,
)

SEA_NON_CIS_RE = re.compile(
    r"\b(cambodia|phnom\s+penh|sihanoukville|myanmar|philippines|manila|indonesia|jakarta|vietnam)\b",
    re.IGNORECASE,
)
TG_HANDLE_SHORT_RE = re.compile(r"\btg\s*[:@]\s*@?[a-z0-9_]{3,}\b", re.IGNORECASE)

# Очистка верхней социальной строки LinkedIn («X likes this», «Y commented on this») и таймстемпов
SOCIAL_ACTIVITY_LINE_RE = re.compile(
    r"^.*\b(?:likes\s+this|liked\s+this|commented|reposted\s+this|finds\s+this\s+\w+|"
    r"celebrates\s+this|supports\s+this|loves\s+this|нравится\s+это|прокомментировал|"
    r"поделился|отметил)\b.*$",
    re.IGNORECASE,
)

HEADER_NOISE_LINE_RE = re.compile(
    r"^(?:feed\s+post|публикация\s+в\s+ленте|•\s*(?:1st|2nd|3rd\+?|\d-й)|"
    r"(?:now|\d{1,2}\s*(?:m|min|h|hr|d|w|mo|мин|ч|д|дн|нед|мес)\.?)[\s•]*(?:edited|изменено)?[\s•]*|"
    r"follow|connect|отслеживать|установить\s+контакт|visit\s+my\s+website|visit\s+website|"
    r"book\s+an\s+appointment|learn\s+more|see\s+translation|показать\s+перевод)$",
    re.IGNORECASE,
)

# Правила распознавания географии и страны ремоута по тексту поста
GEO_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "global",
        "Global / Worldwide",
        re.compile(r"\b(worldwide|global\s+remote|remote\s+global|anywhere\s+in\s+the\s+world|work\s+from\s+anywhere|любая\s+страна|по\s+всему\s+миру)\b", re.IGNORECASE),
    ),
    (
        "mena",
        "MENA / ОАЭ",
        re.compile(r"\b(dubai|uae|abu\s+dhabi|united\s+arab\s+emirates|saudi|riyadh|ksa|qatar|doha|mena|дуба[йе]|оаэ|саудовск)\b", re.IGNORECASE),
    ),
    (
        "cis",
        "СНГ / Кипр / Армения",
        re.compile(r"\b(moscow|russia|russian\s+federation|belarus|minsk|kazakhstan|almaty|astana|armenia|yerevan|georgia|tbilisi|cyprus|limassol|larnaca|serbia|belgrade|uzbekistan|tashkent|cis|москв[ае]|росси[яи]|рф|снг|минск|алматы|астана|ереван|тбилиси|кипр|лимассол|белград)\b", re.IGNORECASE),
    ),
    (
        "us_ca",
        "США / Канада",
        re.compile(r"\b(united\s+states|u\.s\.a?\.?|usa|remote\s*[·\-–(]\s*us\b|us\s+remote|us-based|new\s+york|nyc|san\s+francisco|bay\s+area|california|boston|chicago|austin|seattle|miami|new\s+jersey|michigan|canada|toronto|vancouver|est\/pst|us\s+time\s*zone|сша|канада)\b", re.IGNORECASE),
    ),
    (
        "eu_uk",
        "Европа / UK",
        re.compile(r"\b(united\s+kingdom|\buk\b|london|europe|eu\s+remote|emea|germany|berlin|munich|netherlands|amsterdam|france|paris|spain|madrid|barcelona|sweden|stockholm|switzerland|zurich|poland|warsaw|portugal|lisbon|ireland|dublin|austria|italy|европ[ае]|лондон|берлин|варшав)\b", re.IGNORECASE),
    ),
    (
        "apac",
        "APAC / Азия / Сингапур",
        re.compile(r"\b(singapore|india|bangalore|bengaluru|hyderabad|mumbai|pune|australia|sydney|melbourne|japan|tokyo|cambodia|phnom\s+penh|vietnam|thailand|indonesia|malaysia|philippines|apac)\b", re.IGNORECASE),
    ),
    (
        "latam",
        "LATAM",
        re.compile(r"\b(latam|latin\s+america|brazil|mexico|argentina|colombia)\b", re.IGNORECASE),
    ),
]

REMOTE_WORD_RE = re.compile(r"\b(remote|удаленн[оая]|удалённ[оая]|удаленка|удалёнка|wfh)\b", re.IGNORECASE)
HYBRID_WORD_RE = re.compile(r"\b(hybrid|гибрид\w*)\b", re.IGNORECASE)
ONSITE_WORD_RE = re.compile(r"\b(on-?site|in-?office|офис)\b", re.IGNORECASE)


def strip_linkedin_card_header(raw_text: str) -> str:
    """
    Удаляет динамическую шапку карточки LinkedIn («Feed post», «X likes this», «39m •», «Follow»),
    чтобы хеш текста оставался неизменным при старении поста с 39 минут до 2 часов.
    """
    non_empty = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    cleaned_lines: list[str] = []

    for idx, ln in enumerate(non_empty):
        if idx < 10 and (SOCIAL_ACTIVITY_LINE_RE.match(ln) or HEADER_NOISE_LINE_RE.match(ln)):
            continue
        cleaned_lines.append(ln)

    return "\n".join(cleaned_lines).strip()


def extract_real_author_from_card_text(raw_text: str, current_author: str | None, current_headline: str | None) -> tuple[str | None, str | None]:
    """
    Восстанавливает реального автора и его должность из текста карточки, если в начале поста была плашка
    «Elena Liapina commented» или вместо должности попал бейдж «• 2nd».
    """
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    filtered: list[str] = []
    for ln in lines[:12]:
        if ln.lower() in {"feed post", "публикация в ленте"}:
            continue
        if SOCIAL_ACTIVITY_LINE_RE.match(ln):
            continue
        filtered.append(ln)

    author = current_author
    headline = current_headline
    if headline and re.match(r"^[•·\s]*(?:1st|2nd|3rd\+|\d-й)$", headline.strip(), re.IGNORECASE):
        headline = None

    if filtered:
        # Первая содержательная строка после социальной шапки — имя автора или название компании
        candidate_name = filtered[0]
        if not HEADER_NOISE_LINE_RE.match(candidate_name) and len(candidate_name) <= 80:
            if not author or (current_author and SOCIAL_ACTIVITY_LINE_RE.match(f"{current_author} commented") and candidate_name != current_author):
                author = candidate_name

        # Ищем строку заголовка профиля между именем и таймстемпом «2h •»
        if not headline:
            for sub in filtered[1:5]:
                if HEADER_NOISE_LINE_RE.match(sub):
                    continue
                if re.match(r"^[•·\s]*(?:1st|2nd|3rd\+|\d-й)$", sub, re.IGNORECASE):
                    continue
                if len(sub) <= 180:
                    headline = sub
                    break

    return author, headline


def detect_cis_author(
    author_name: str | None,
    author_headline: str | None,
    post_text: str,
    post_language: str,
) -> bool:
    """
    Определяет, принадлежит ли пост русскоязычному автору / выходцу из СНГ
    (даже если сам пост написан на английском языке).
    """
    if post_language == "ru":
        return True

    combined_meta = f"{author_name or ''} {author_headline or ''}".strip()
    if CYRILLIC_CHAR_RE.search(combined_meta) or CYRILLIC_CHAR_RE.search(post_text):
        return True

    if SEA_NON_CIS_RE.search(combined_meta) or SEA_NON_CIS_RE.search(post_text[:600]):
        return False

    if CIS_ECOSYSTEM_RE.search(combined_meta) or CIS_ECOSYSTEM_RE.search(post_text[:800]):
        return True

    if TG_HANDLE_SHORT_RE.search(combined_meta):
        return True

    if author_name:
        tokens = re.findall(r"[a-zA-Z]+", author_name.lower())
        if tokens and tokens[0] in CIS_GIVEN_NAMES:
            return True
        if len(tokens) >= 2 and CIS_SURNAME_RE.search(tokens[-1]):
            if (
                tokens[0] in CIS_GIVEN_NAMES
                or tokens[-1].endswith(
                    (
                        "ova", "eva", "ina", "yna", "skaya", "skiy", "enko", "senka",
                        "ko", "yuk", "chuk", "vich", "idze", "shvili", "skikh",
                    )
                )
            ):
                return True

    return False


def infer_geo_and_format(
    post_text: str,
    author_headline: str | None = None,
    llm_format: str | None = None,
    llm_region: str | None = None,
    llm_location_label: str | None = None,
) -> tuple[str, str, str]:
    """
    Определяет кортеж (work_format, geo_region, location_label):
    Объединяет оценку LLM с детерминированным распознаванием стран и режима удалёнки.
    """
    haystack = f"{post_text}\n{author_headline or ''}"

    work_format = llm_format if llm_format in {"remote", "hybrid", "onsite"} else "unknown"
    if work_format == "unknown":
        if REMOTE_WORD_RE.search(post_text):
            work_format = "remote"
        elif HYBRID_WORD_RE.search(post_text):
            work_format = "hybrid"
        elif ONSITE_WORD_RE.search(post_text):
            work_format = "onsite"

    valid_regions = {"global", "us_ca", "eu_uk", "mena", "cis", "apac", "latam"}
    geo_region = llm_region if llm_region in valid_regions else "unknown"
    detected_label = ""

    for reg_code, reg_label, pattern in GEO_PATTERNS:
        if pattern.search(haystack):
            if geo_region == "unknown":
                geo_region = reg_code
            detected_label = reg_label
            break

    clean_llm_label = (llm_location_label or "").strip()
    if clean_llm_label and clean_llm_label.lower() not in {
        "unknown",
        "не указана",
        "локация не указана",
        "n/a",
        "none",
    }:
        location_label = clean_llm_label[:64]
    elif detected_label:
        prefix = "Remote • " if work_format == "remote" and "Remote" not in detected_label else ""
        location_label = f"{prefix}{detected_label}"
    elif work_format == "remote":
        location_label = "Remote (страна не уточнена)"
    else:
        location_label = "Локация не указана"

    return work_format, geo_region, location_label


def count_boolean_operators(query: str) -> int:
    """Считает число булевых операторов AND/OR (в LinkedIn Content Search жёсткий лимит <= 5 операторов)."""
    return len(re.findall(r"\b(?:AND|OR)\b", query))


def generate_search_queries_from_roles(
    tier_1_titles: list[str],
    tier_2_titles: list[str],
    include_russian: bool = True,
    include_english: bool = True,
) -> list[dict[str, Any]]:
    """
    Генерирует эмпирически выверенную матрицу запросов LinkedIn (строго <= 5 булевых операторов в каждом!):
    - Поиск по 1-му кругу и подпискам (postedBy=["first","following"]) без языковых сужений;
    - RU/СНГ: «ищем|вакансия|ищет» + роли и «роль + тг|tg|личные» без datePosted, сортировка Latest;
    - Дозированные EN-запросы с past-week + date_posted для баланса ~50/50.
    """
    queries: list[dict[str, Any]] = []
    seen_q: set[str] = set()

    def _add(
        qid: str,
        tier: str,
        q_str: str,
        default_period: str = "past-month",
        sort_by: str = "date_posted",
        posted_by: list[str] | None = None,
    ) -> None:
        if count_boolean_operators(q_str) > 5:
            raise ValueError(f"Превышен лимит 5 булевых операторов LinkedIn в запросе: {q_str}")
        pb_key = ",".join(posted_by or [])
        key = f"{q_str}|{default_period}|{sort_by}|{pb_key}"
        if key not in seen_q:
            seen_q.add(key)
            entry: dict[str, Any] = {
                "id": qid,
                "tier": tier,
                "query": q_str,
                "default_period": default_period,
                "sort_by": sort_by,
            }
            if posted_by:
                entry["posted_by"] = posted_by
            queries.append(entry)

    all_top_en = [
        t.strip()
        for t in [*tier_1_titles, *tier_2_titles]
        if t.strip() and not CYRILLIC_CHAR_RE.search(t)
    ]
    if include_russian and all_top_en:
        net_slice = all_top_en[:5]
        net_expr = " OR ".join(f'"{t}"' for t in net_slice)
        if len(net_slice) > 1:
            net_expr = f"({net_expr})"
        # <= 4 операторов OR: ищет любые посты (RU и EN) от 1-го круга и подписок пользователя
        _add(
            "net_first_following_roles",
            "tier_1",
            net_expr,
            "past-month",
            "date_posted",
            posted_by=["first", "following"],
        )

    def _process_tier(titles: list[str], tier_name: str) -> None:
        en_titles = [t.strip() for t in titles if t.strip() and not CYRILLIC_CHAR_RE.search(t)]
        ru_titles = [t.strip() for t in titles if t.strip() and CYRILLIC_CHAR_RE.search(t)]

        if include_russian:
            # Группируем по 3 роли + 3 русских маркера = максимум 5 булевых операторов, БЕЗ datePosted (default_period='none' + date_posted)
            for i in range(0, min(len(en_titles), 6), 3):
                chunk = en_titles[i : i + 3]
                roles_or = f'"{chunk[0]}"' if len(chunk) == 1 else "(" + " OR ".join(f'"{c}"' for c in chunk) + ")"
                _add(
                    f"ru_ischem_vac_{tier_name}_{i // 3 + 1}",
                    tier_name,
                    f'("ищем" OR "вакансия" OR "ищет") AND {roles_or}',
                    "none",
                    "date_posted",
                )
                _add(
                    f"ru_prep_v_{tier_name}_{i // 3 + 1}",
                    tier_name,
                    f"{roles_or} AND в",
                    "none",
                    "date_posted",
                )
            # Рекрутерские посты «роль + контакт в телеграме» без слов «ищем/вакансия» (ровно 5 операторов)
            if en_titles:
                tg_chunk = en_titles[:3]
                tg_roles = f'"{tg_chunk[0]}"' if len(tg_chunk) == 1 else "(" + " OR ".join(f'"{c}"' for c in tg_chunk) + ")"
                _add(
                    f"ru_tg_{tier_name}_1",
                    tier_name,
                    f'{tg_roles} AND ("тг" OR "tg" OR "личные")',
                    "none",
                    "date_posted",
                )

            # Русскоязычные тайтлы только в кавычках и с триггером вакансии: без него поиск возвращает новости и подкасты
            if ru_titles:
                ru_chunk = ru_titles[:3]
                ru_roles = f'"{ru_chunk[0]}"' if len(ru_chunk) == 1 else "(" + " OR ".join(f'"{c}"' for c in ru_chunk) + ")"
                _add(
                    f"ru_ischem_native_{tier_name}_1",
                    tier_name,
                    f'("ищем" OR "вакансия" OR "ищет") AND {ru_roles}',
                    "none",
                    "date_posted",
                )

        if include_english:
            # Группируем до 3 EN-ролей + AND "hiring" = максимум 3 булевых оператора
            for i in range(0, min(len(en_titles), 6), 3):
                chunk = en_titles[i : i + 3]
                role_expr = f'"{chunk[0]}"' if len(chunk) == 1 else "(" + " OR ".join(f'"{c}"' for c in chunk) + ")"
                _add(
                    f"en_latest_{tier_name}_{i // 3 + 1}",
                    tier_name,
                    f'{role_expr} AND "hiring"',
                    "past-week",
                    "date_posted",
                )

    _process_tier(tier_1_titles[:6], "tier_1")
    _process_tier(tier_2_titles[:4], "tier_2")
    return queries
