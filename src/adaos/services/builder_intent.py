"""Typed user-intent capture and deterministic Prototype Brief compilation."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator


INTENT_SCHEMA = "adaos.builder.intent.v1"
PROTOTYPE_BRIEF_SCHEMA = "adaos.builder.prototype_brief.v1"


def process_constraint_kind(statement: str) -> str | None:
    """Recognize explicit Builder instructions, not arbitrary negative UI rules.

    These clauses retain their evidence but are verified by authoring/process
    review, not by adding widgets. Ambiguous clauses stay UI requirements.
    """
    text = re.sub(r"\s+", " ", str(statement)).strip().rstrip(".!;")
    text = re.sub(
        r"^the prototype visibly and coherently satisfies:\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    rules = {
        "stage_boundary": (
            r"(?:это )?только prototype:\s*никаких automation/codex, публикации, установки beta или внешних операций",
            r"(?:do not|don't|never) (?:start|run|begin) (?:automation|codex)(?:\s*(?:,|or|and)\s*(?:automation|codex|beta preparation|trial preparation|publish|publication))*(?: automatically)?",
            r"(?:do not|don't|never) publish(?: (?:yet|automatically))?",
            r"(?:refine|update) the current .{1,100} prototype \d+ only",
            r"after applying,? stop for (?:independent )?prototype review",
            r"(?:stop|pause) for (?:independent )?prototype review after applying",
            r"(?:stop|pause) for (?:independent )?prototype review",
            r"this is a prototype (?:correction|change|iteration),? not an? (?:automation|implementation)(?: or publication)? request",
            r"no\s+.{1,240}\s+(?:is|are)\s+allowed\s+by\s+(?:this|the)\s+prototype",
            r"не (?:запускай|начинай|запускать) (?:автоматизацию|codex)(?: и не публикуй)?",
            r"не (?:запускай|начинай|запускать) (?:автоматизацию|codex)(?:\s*(?:,|или|и)\s*(?:подготовку (?:beta|trial)|публикацию))+(?: автоматически)?",
            r"после применения остановись (?:для|перед) (?:независимой )?проверки? прототипа",
        ),
        "data_isolation": (
            r"(?:do not|don't|never) (?:inspect|read|copy|access)(?: (?:or|and) (?:inspect|read|copy|access))* (?:the )?(?:(?:installed|workspace|trial|stable|production|live|current)[ /]+)+(?:records|data|settings(?: values)?|configuration|credentials|secrets)(?:[, /]*(?:or |and )?(?:records|data|settings(?: values)?|configuration|credentials|secrets))*",
            r"(?:do not|don't|never) (?:inspect|read|copy|access) (?:the )?(?:installed|workspace|trial|stable|production|live|current) (?:records|data|settings|configuration|credentials|secrets)(?:[, /]*(?:or |and )?(?:records|data|settings|configuration|credentials|secrets))*?(?: into .+)?",
            r"use (?:only )?synthetic .{0,80}(?:records|data|fixtures) only",
            r"prototype must never call .{1,160} or contain (?:real )?.{1,160}(?:credentials|tokens|mail|secrets)",
            r"(?:не читай|не копируй|не просматривай) (?:установленные|рабочие|реальные|пользовательские) (?:данные|записи|настройки|секреты)(?:[, ]+(?:и |или )?(?:данные|записи|настройки|секреты))*",
        ),
        "source_preservation": (
            r"с нуля, не редактирование прежнего [a-z0-9_.-]+",
            r"do not rename the existing (?:resource )?field identifiers(?: merely to qualify references)?",
            r"reference qualification and field identity are different",
            r"use the existing languages(?: and preserve working behavior)?",
            r"preserve the current .{1,160}\bwebui\.json\b.{0,320}",
            r"preserve the current .{1,160}\bstructure and behavior\b",
            r"set \bdryrun\b to (?:true|false) on every \bmcp datasource\b.{0,160}",
            r"make exactly one copy edit in widget [a-z0-9_.-]+(?:,? item [a-z0-9_.-]+)?: .{1,360}",
            r"(?:in )?widget [a-z0-9_.-]+(?: item [a-z0-9_.-]+)?,? change (?:only )?.{1,360}",
            r"produce one coherent prototype revision(?: containing only .{1,240})?",
            r"correct the current .{1,160} revision \d+ after .{1,160} review",
            r"keep all requirements and synthetic records,? but make .{1,240} changes in one revision",
            r"the (?:wide|compact|desktop|mobile|browser) review (?:showed|found|observed|revealed) .{1,320}",
            r"this is the single allowed chat correction",
            r"fix (?:both|the) observed failures without expanding the product",
            r"(?:do\s+not|don't)\s+change\s+.{1,320}\b(?:layout|resources?|relationships?|records?|views?|commands?|fields?|operations?|behavio(?:u)?r)\b.*",
            r"\u043d\u0435\s+\u043c\u0435\u043d\u044f\u0439\s+.{1,320}\b(?:layout|resources?|relationships?|seed\s+records?|views?|\u043a\u043e\u043c\u0430\u043d\u0434\w*|\u043f\u043e\u043b\w*|\u043e\u043f\u0435\u0440\u0430\u0446\w*|\u043f\u043e\u0432\u0435\u0434\u0435\u043d\w*)\b.*",
            r".*\b(?:translat\w*|\u043f\u0435\u0440\u0435\u0432(?:\u0435\u0434|\u043e\u0434)\w*)\b.{0,240}\b(?:empty\s+states?|option\s+labels?|statuses?)\b.*",
            r".*\b(?:cold|warm|warn|connected|degraded|disconnected|pending|linked|not\s+issued)\s*=\s*[«\"'].*",
            r"(?:use only supported semantic commands create/update/delete on collection/editor(?: views)?|используй только поддерживаемые semantic commands create/update/delete на collection/editor(?: views)?)",
            r"(?:сохрани|сохраняй|preserve|keep) schema semantic_v2 (?:и|and) (?:устрани|исправь|eliminate|fix) (?:любые |any )?(?:ошибки|errors) semantic validation",
            r"(?:it )?must never (?:create|copy|fork|edit)(?:,? (?:or|and)? ?(?:create|copy|fork|edit))* (?:a |the )?provider implementation",
            r"(?:сохрани|используй) (?:существующие|текущие) языки(?: интерфейса)?",
            r"не переименовывай (?:существующие )?идентификаторы полей",
            r"(?:preserve|keep|retain)\s+(?:the\s+)?existing\s+.{1,320}\b(?:resources?|fields?|commands?|operations?|locali[sz]ation|views?|tasks?|audit)\b.*",
            r"сохран\w*\s+существующ\w*\s+.{1,320}\b(?:resources?|fields?|commands?|operations?|locali[sz]ation|codex|readiness|audit|ресурс\w*|пол\w*|команд\w*|операц\w*|локализ\w*|задач\w*|аудит\w*)\b.*",
        ),
        "model_execution": (
            r"(?:используй|использовать) (?:выбранную )?модель (?:личного )?chatgpt [a-z0-9_.-]+",
            r"(?:use|select) (?:the )?(?:selected )?(?:personal )?chatgpt model [a-z0-9_.-]+",
            r"(?:работа|прототипирование) строго без mcp(?: и других инструментов модели)?(?:: вся необходимая справка и контракты переданы в полном контексте)?",
            r"(?:work|prototype) (?:strictly )?without mcp(?: or other model tools)?",
            r"не проси подключать mcp и не утверждай, что обращался к нему",
        ),
        "automation_scope": (
            r"(?:describe|document|outline|explain) (?:the )?(?:implementation|data migration|implementation/data migration)(?: work)? (?:needed by|required (?:by|for)|for) (?:the )?(?:automation|codex)(?: (?:stage|phase))?",
            r"(?:do not|don't|never) (?:claim|imply) (?:that )?prototype (?:persistence|storage|execution) (?:is|equals) (?:production|installed|real) (?:persistence|storage|execution)",
            r"(?:опиши|опишите|задокументируй) (?:работы по )?(?:реализации|миграции данных|реализации и миграции данных)(?: для|,? необходимые для) (?:этапа )?автоматизации",
            r"не (?:выдавай|выдавайте) (?:хранение данных|исполнение) прототипа за (?:production|промышленное) (?:хранение данных|исполнение)",
            r"(?:real|actual) .{1,160} belong(?:s)? to automation",
            r"(?:real|actual) .{1,160} (?:is|are) for (?:the )?automation (?:stage|phase)(?: later)?",
        ),
    }
    for kind, patterns in rules.items():
        if any(re.fullmatch(pattern, text, re.IGNORECASE) for pattern in patterns):
            return kind
    return None

_ABI_ROOT = Path(__file__).resolve().parents[1] / "abi"
_REF_PATTERN = re.compile(
    r"(?:https?://[^\s<>()]+|(?:project|change|scenario|skill|modal):[A-Za-z0-9_.:/-]+)",
    flags=re.IGNORECASE,
)
_INLINE_CODE_PATTERN = re.compile(r"`[^`\r\n]+`")
_DOTTED_IDENTIFIER_PATTERN = re.compile(
    r"\b[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z][A-Za-z0-9_-]*)+\b"
)
_VERSION_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])(?:[vV])?\d+\.\d+(?:\.\d+)*(?![A-Za-z0-9_])"
)
_CYRILLIC_PATTERN = re.compile(r"[\u0400-\u04ff]")
_AUTHORING_PATTERNS = (
    re.compile(
        r"\b(?:create|build|make|design)\b.{0,60}?\b(?:applications?|apps?|pages?|screens?|interfaces?|prototypes?|scenarios?)\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:show|produce|prepare|make|build)\b.{0,40}\b(?:first|initial)\s+"
        r"(?:version|prototype)\b(?:\s+(?:usable|useful|practical|working))?(?:\s+now)?",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:создай|создайте|сделай|сделайте|разработай|подготовь)\w*\b.{0,60}?"
        r"\b(?:приложение|сценарий|интерфейс|прототип|экран|страницу)\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:покаж|сделай|сделайте|подготовь)\w*\b.{0,40}"
        r"\b(?:перв\w*|рабоч\w*|содержательн\w*|пригодн\w*)\b.{0,24}"
        r"\b(?:верси\w*|прототип\w*)\b",
        flags=re.IGNORECASE,
    ),
)
_AUTHORING_TITLE = re.compile(
    r'''\s*(?:(?:named|called|с\s+названием|под\s+названием)\s+)?'''
    r'''(?:"[^"\n]+"|'[^'\n]+'|\u00ab[^\u00bb\n]+\u00bb|\u201c[^\u201d\n]+\u201d)''',
    flags=re.IGNORECASE,
)
_OPERATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "search",
        re.compile(
            r"\b(?:search|lookup|искать|поиск)\w*\b",
            re.IGNORECASE,
        ),
    ),
    ("filter", re.compile(r"\b(?:filter|фильтр|фильтрац)\w*\b", re.IGNORECASE)),
    ("sort", re.compile(r"\b(?:sort|order by|сортир|упорядоч)\w*\b", re.IGNORECASE)),
    (
        "inspect",
        re.compile(
            r"\b(?:inspect|open|view|review|see|scan|browse|find|найти|наход|"
            r"откр|просмотр|просматр|изуч)\w*\b|\bсравнивать\b|"
            r"\bпровер(?:ить|ять|яет|яют|ял|яла|яли|ь|ьте)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "list",
        re.compile(
            r"\b(?:list|show|display|перечис|покаж|отобраз)\w*\b", re.IGNORECASE
        ),
    ),
    (
        "create",
        re.compile(
            r"\b(?:add(?:s|ed|ing)?|creat(?:e|es|ed|ing)|captur(?:e|es|ed|ing)|"
            r"record(?:s|ed|ing)?|добав\w*|созда\w*|запис(?:а|ы)\w*|запиш\w*|"
            r"(?:собир\w*|собра\w*|состав\w*|формир\w*)\s+заявк\w*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "assign",
        re.compile(
            r"\b(?:assign|delegate|поруч)\w*\b|\bназнач(?!енн|ени)\w*\b",
            re.IGNORECASE,
        ),
    ),
    (
        "transition",
        re.compile(
            r"\b(?:move|advance|transition|close|complete|finish|submit|approve|reject|cancel|"
            r"перемещ|перевод|закры|заверш|отправ|соглас|одобр|отклон|отмен)\w*\b|"
            r"\b(?:change|set|смен|меня)\w*\s+status\b|"
            r"\b(?:смен|меня)\w*\s+статус\w*\b",
            re.IGNORECASE,
        ),
    ),
    (
        "update",
        re.compile(
            r"\b(?:(?:edit(?:s|ed|ing)?|updat(?:e|es|ed|ing)|"
            r"chang(?:e|es|ed|ing)|mark(?:s|ed|ing)?)\b|"
            r"(?:редактир|измен|отмет|перенос)\w*\b)",
            re.IGNORECASE,
        ),
    ),
    ("archive", re.compile(r"\b(?:archive|архив)\w*\b", re.IGNORECASE)),
    ("delete", re.compile(r"\b(?:delete|remove|удал)\w*\b", re.IGNORECASE)),
)
_READ_OPERATIONS = {"list", "inspect", "search", "filter", "sort"}
_QUERY_STATE_NOUN_PATTERN = re.compile(
    r"\b(?:empty|no[- ]results?|loading|error)[- ]+(?:search|filter)(?:[- ]+results?)?[- ]+states?\b|"
    r"\b(?:search|filter)[- ]+(?:empty|no[- ]results?|loading|error)[- ]+states?\b|"
    r"\bсостояни\w*\s+(?:пуст\w*|ошибк\w*|загрузк\w*)\s+(?:поиск\w*|фильтр\w*)\b",
    re.IGNORECASE,
)
_CAPTURE_ATTACHMENT_PATTERN = re.compile(
    r"\b(?:(?:attach|upload)\w*[^.!?;\n]{0,80}(?:photos?|images?|pictures?|files?|attachments?|documents?)|"
    r"(?:add|capture)\w*\s+(?:(?!(?:to|about|for|of)\b)\w+\s+){0,3}(?:photos?|images?|pictures?|files?|attachments?|documents?)|"
    r"(?:photos?|images?|pictures?|files?|attachments?|documents?).{0,40}(?:attach|upload)\w*|"
    r"добав\w*\s+(?:\w+\s+)?(?:(?:\w+,\s*){0,3}\w+\s+и\s+)?(?:фото\w*|изображени\w*|снимок|файл\w*|вложени\w*|документ\w*)|"
    r"(?:прилож(?:ить|и|ите)|прикреп\w*|загруз(?:ить|и|ите|им|ят|ишь|ит)|загруж(?:ать|ает|ают|ай|айте))\b[^.!?;\n]{0,80}"
    r"(?:\u0444\u043e\u0442\u043e|\u0438\u0437\u043e\u0431\u0440\u0430\u0436|\u0441\u043d\u0438\u043c\u043e\u043a|\u0444\u0430\u0439\u043b|\u0432\u043b\u043e\u0436\u0435\u043d|\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442)\w*|"
    r"(?:\u0444\u043e\u0442\u043e|\u0438\u0437\u043e\u0431\u0440\u0430\u0436|\u0441\u043d\u0438\u043c\u043e\u043a|\u0444\u0430\u0439\u043b|\u0432\u043b\u043e\u0436\u0435\u043d|\u0434\u043e\u043a\u0443\u043c\u0435\u043d\u0442)\w*.{0,40}"
    r"(?:прилож(?:ить|и|ите)|прикреп\w*|загруз(?:ить|и|ите|им|ят|ишь|ит)|загруж(?:ать|ает|ают|ай|айте)))\b",
    re.IGNORECASE,
)
_REPEATED_COLLECTION_PATTERN = re.compile(
    r"\b(?:repeat(?:able|ed)?\s+(?:collections?|lists?|groups?|rows?|items?|entries)|"
    r"(?:collections?|lists?|groups?|rows?|items?|entries)\s+(?:that\s+)?(?:repeat|can\s+be\s+added)|"
    r"\u043f\u043e\u0432\u0442\u043e\u0440\u044f\u0435\u043c\w*\s+(?:\u0441\u043f\u0438\u0441\u043e\u043a|\u0433\u0440\u0443\u043f\u043f|\u0441\u0442\u0440\u043e\u043a|\u043f\u0443\u043d\u043a\u0442|\u044d\u043b\u0435\u043c\u0435\u043d\u0442)\w*|"
    r"(?:\u0441\u043f\u0438\u0441\u043e\u043a|\u0433\u0440\u0443\u043f\u043f\u0430)\w*\s+\u0441\s+\u0432\u043e\u0437\u043c\u043e\u0436\u043d\u043e\u0441\u0442\w*\s+\u0434\u043e\u0431\u0430\u0432\w*)\b",
    re.IGNORECASE,
)
_PER_ITEM_CAPTURE_PATTERN = re.compile(
    r"\b(?:each|every|per)\s+(?:item|entry|row|check)\w*\b|"
    r"\b(?:\u043a\u0430\u0436\u0434)\w*\s+(?:\u043f\u0443\u043d\u043a\u0442|\u044d\u043b\u0435\u043c\u0435\u043d\u0442|\u0441\u0442\u0440\u043e\u043a|\u043f\u0440\u043e\u0432\u0435\u0440\u043a)\w*\b",
    re.IGNORECASE,
)
_RESPONSIVE_PATTERN = re.compile(
    r"\b(?:mobile|compact|phone|tablet|desktop|wide|responsive|мобильн|компактн|телефон|планшет|десктоп|адаптив)\w*\b",
    re.IGNORECASE,
)
_ACCESSIBILITY_PATTERN = re.compile(
    r"\b(?:accessib|keyboard|screen reader|a11y|доступност|клавиатур|экранн\w+ диктор)\w*\b",
    re.IGNORECASE,
)
_WORKFLOW_STATES_PATTERNS = (
    re.compile(r"\bthrough\s+(?P<states>[^.!?]+)", re.IGNORECASE),
    re.compile(r"\b(?:через|по статусам)\s+(?P<states>[^.!?]+)", re.IGNORECASE),
)
_EXPLICIT_STATE_LIST_PATTERN = re.compile(
    r"\b(?:model|represent|show|include|support)\s+"
    r"(?P<states>[^.!?;]{1,500}\b(?:states?|statuses?))(?=[.!?;]|$)",
    re.IGNORECASE,
)
_EXPLICIT_STATE_ITEM_PATTERN = re.compile(
    r"\b(?:ready|pending|warning|warn|empty|loading|offline|error|fail(?:ed|ure)?|"
    r"permission[-_ ]denied|authorization[-_ ]required|connected|success|blocked|"
    r"reusable[-_ ]account[-_ ]available|"
    r"disabled|unavailable|busy|draft|complete(?:d)?|unfinished|incomplete|overdue|"
    r"mobile\s+preview|clean[- ]after[- ]reject|progress|processing|cancelling|cancelled|"
    r"retryable|delivery|qa|no[-_ ]+\w+|without[-_ ]+\w+)\b",
    re.IGNORECASE,
)
_REPRESENTATIVE_STATE_SIGNAL_PATTERN = re.compile(
    r"\b(?:empty|no|none|without|unassigned|unfinished|incomplete|draft|completed?|"
    r"authorization[-_ ]required|auth[-_ ]required|reusable[-_ ]account[-_ ]available|"
    r"connected|permission[-_ ]denied|provider[-_ ]error|success|"
    r"unfilled|understaffed|fully\s+staffed|blocked|disabled|loading|offline|error|failed?|forbid|prevent|overdue|late|"
    r"conflict\w*|unavailable|busy|waiting\s+for\s+(?:a\s+)?decision|pending\s+states?|"
    r"пуст\w*|нет|без|неназнач\w*|не\s+назнач\w*|незаверш\w*|чернов\w*|"
    r"заверш\w*|заблокир\w*|недоступ\w*|загруз\w*|офлайн\w*|ошиб\w*|"
    r"неуспеш\w*|запрет\w*|нельзя|просроч\w*|конфликт\w*|занят\w*|состояни\w*\s+ожидани\w*)\b",
    re.IGNORECASE,
)
_NON_STATE_CONTINUITY_PATTERN = re.compile(
    r"\bwithout\s+(?:losing|leaving|closing|hiding|resetting|naming|overwriting|"
    r"storing|changing|modifying|exposing|including|using|claiming|pretending)\b|"
    r"\bwithout\s+(?:a\s+)?master(?:/|[- ]+)detail\b|"
    r"\bбез\s+(?:master(?:/|[- ]+)detail|скрытия\s+операц\w*\s+в\s+detail\s+sheet)\b|"
    r"\b(?:translat\w*|\u043f\u0435\u0440\u0435\u0432(?:\u0435\u0434|\u043e\u0434)\w*)\b.{0,240}"
    r"\b(?:empty\s+states?|option\s+labels?|statuses?)\b|"
    r"\b(?:cold|warm|warn|connected|degraded|disconnected|pending|linked|not\s+issued)"
    r"\s*=\s*[«\"']|"
    r"\b(?:keep|preserve|retain)\w*\s+(?:the\s+)?(?:queue|list|context|selection)\b|"
    r"\b(?:\u043d\u0435\s+\u0442\u0435\u0440\u044f|\u0431\u0435\u0437\s+\u043f\u043e\u0442\u0435\u0440\u0438|\u0441\u043e\u0445\u0440\u0430\u043d)\w*.{0,24}"
    r"(?:\u043e\u0447\u0435\u0440\u0435\u0434|\u0441\u043f\u0438\u0441\u043e\u043a|\u043a\u043e\u043d\u0442\u0435\u043a\u0441\u0442|\u0432\u044b\u0431\u043e\u0440)\w*\b",
    re.IGNORECASE,
)
_JOB_SEPARATOR_PATTERN = re.compile(
    r"[,;:]|\b(?:and\s+then|then|and|or|but|while|"
    r"и\s+затем|затем|и|или|либо|а\s+затем|а)\b",
    re.IGNORECASE,
)

_EXCLUSION_END_PATTERN = re.compile(
    r"\b(?:не\s+(?:нужн\w*|требу\w*)|not\s+(?:needed|required|necessary))\s*$|"
    r"^no\b.+\b(?:is|are)\s+(?:needed|required|necessary)\s*$", re.IGNORECASE
)
_EXCLUSION_START_PATTERN = re.compile(
    r"^(?:do\s+not|don't)\s+(?:implement|include)\b|"
    r"^(?:do\s+not|don't)\s+(?:add|remove|delete|create|reorder|rename|change|modify|represent)\b|"
    r"^не\s+(?:реализ\w*|включ\w*)\b", re.IGNORECASE
)


def partition_intent_scope(statement: str) -> tuple[str, list[dict[str, Any]]]:
    """Keep explicit scope exclusions as evidence, not required implementation work."""
    chars = list(statement)
    exclusions = []
    for clause, start, end in _clauses(statement):
        contrasts = list(re.finditer(r"\b(?:but|но)\s+", clause, re.IGNORECASE))
        segments = zip([0, *[match.end() for match in contrasts]], [*[match.start() for match in contrasts], len(clause)])
        for begin, finish in segments:
            begin, finish = _trim_job_span(clause, begin, finish)
            segment = clause[begin:finish]
            if not (_EXCLUSION_END_PATTERN.search(segment) or _EXCLUSION_START_PATTERN.search(segment)):
                continue
            segment_start, segment_end = start + begin, start + finish
            exclusions.append({"id": f"exclusion:{len(exclusions) + 1:02d}", "statement": segment,
                               "evidence": [f"intent.statement#char={segment_start}:{segment_end}"], "confidence": 1.0})
            chars[segment_start:segment_end] = " " * (segment_end - segment_start)
    return "".join(chars), exclusions


def _digest(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@lru_cache(maxsize=2)
def _validator(filename: str) -> Draft202012Validator:
    schema = json.loads((_ABI_ROOT / filename).read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def _validate(filename: str, value: Mapping[str, Any]) -> None:
    _validator(filename).validate(dict(value))


def _locale(value: str | None, statement: str) -> str:
    token = str(value or "").strip().lower().replace("_", "-")
    if token:
        return token
    return "ru" if _CYRILLIC_PATTERN.search(statement) else "en"


def _knowledge(
    state: str,
    value: Any = None,
    *,
    evidence: list[str] | None = None,
    confidence: float | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"state": state, "evidence": list(evidence or [])}
    if state == "known":
        result["value"] = copy.deepcopy(value)
    if confidence is not None:
        result["confidence"] = confidence
    return result


def _clauses(statement: str) -> list[tuple[str, int, int]]:
    result: list[tuple[str, int, int]] = []
    # Reference punctuation is not sentence punctuation. Keep original offsets
    # so extracted evidence still points into the exact unmodified statement.
    boundary_text = list(statement)
    protected = (
        *_REF_PATTERN.finditer(statement),
        *_INLINE_CODE_PATTERN.finditer(statement),
        *_DOTTED_IDENTIFIER_PATTERN.finditer(statement),
        *_VERSION_PATTERN.finditer(statement),
    )
    for reference in protected:
        end = reference.end()
        while end > reference.start() and statement[end - 1] in ".!?;":
            end -= 1
        boundary_text[reference.start():end] = "x" * (end - reference.start())
    # A wrapped sentence is still one source clause. Excluding newlines here
    # silently discarded every unfinished line before its continuation.
    for match in re.finditer(r"[^.!?;]+(?:[.!?;]|$)", "".join(boundary_text)):
        raw = statement[match.start():match.end()]
        leading = len(raw) - len(raw.lstrip(" \t\r\n,;:-"))
        value = raw.strip(" \t\r\n,;:-.!?")
        # A numbered-list marker terminates the preceding prose but is not a
        # requirement of its own. Preserve offsets for the retained clause.
        value = re.sub(r"(?:\r?\n\s*)+\d+\s*$", "", value).rstrip(
            " \t\r\n,;:-.!?"
        )
        if re.fullmatch(r"\d+", value):
            continue
        if value:
            start = match.start() + leading
            result.append((value, start, start + len(value)))
    return result


def _authoring_spans(clause: str) -> list[tuple[int, int]]:
    spans = [
        match.span()
        for pattern in _AUTHORING_PATTERNS
        for match in pattern.finditer(clause)
    ]
    # A quoted application title is authoring metadata, not an in-app job.
    return sorted((start, title.end() if (title := _AUTHORING_TITLE.match(clause, end)) else end)
                  for start, end in spans)


def _overlaps_any(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < span_end and end > span_start for span_start, span_end in spans)


def _without_spans(value: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return value
    chars = list(value)
    for start, end in spans:
        chars[start:end] = " " * (end - start)
    return "".join(chars).strip(" \t\r\n,;:-.!?")


def _operation_mentions(
    clause: str, exclusion_spans: list[tuple[int, int]]
) -> list[tuple[str, re.Match[str]]]:
    candidates: list[tuple[int, int, int, str, re.Match[str]]] = []
    exclusion_spans = [*exclusion_spans, *(match.span() for match in _REF_PATTERN.finditer(clause))]
    state_nouns = [match.span() for match in _QUERY_STATE_NOUN_PATTERN.finditer(clause)]
    for priority, (kind, pattern) in enumerate(_OPERATION_PATTERNS):
        for match in pattern.finditer(clause):
            if _overlaps_any(match.start(), match.end(), exclusion_spans):
                continue
            if kind in {"search", "filter"} and _overlaps_any(match.start(), match.end(), state_nouns):
                continue
            candidates.append((match.start(), match.end(), priority, kind, match))
    selected: list[tuple[int, int, int, str, re.Match[str]]] = []
    for candidate in sorted(candidates, key=lambda item: (item[0], item[2], -item[1])):
        if any(
            candidate[0] < existing[1] and candidate[1] > existing[0]
            for existing in selected
        ):
            continue
        selected.append(candidate)
    mentions: list[tuple[str, re.Match[str]]] = []
    for _start, _end, _priority, kind, match in sorted(
        selected, key=lambda item: item[0]
    ):
        matched = match.group(0).lower()
        prefix = clause[: match.start()]
        suffix = clause[match.end():]
        if kind == "create" and matched in {"создания", "создание", "creation"} and (
            re.search(r"\b(?:дата|дату|время|времени|date|time)(?:\s+of)?\s*$", prefix, re.IGNORECASE)
            or re.search(r"[—–-]\s*разные (?:поля|события|поля/события)\b", suffix, re.IGNORECASE)
        ):
            # A creation timestamp (or its distinction from verification) is
            # displayed information, not permission to create the object.
            continue
        if kind == "create" and re.match(
            r"\s+(?:(?:realistic|sample|demo|test)\s+(?:data|records)|"
            r"(?:реалистич\w*|демонстрацион\w*|тестов\w*)\s+данн\w*)\b", suffix, re.IGNORECASE
        ):
            # Fixture authoring is retained as a residual requirement, not a
            # business create operation whose authority/coverage could drift.
            continue
        if kind == "update" and re.search(
            r"\b(?:remove|delete)\s+(?:the\s+)?(?:generic\s+)?$",
            prefix,
            flags=re.IGNORECASE,
        ):
            # "Remove the generic Update Message modal": Update Message is a
            # UI label, not a second mutation requested by the user.
            continue
        if kind in {"create", "update", "delete"} and (
            (
                re.search(r"\bany\s+$", prefix, flags=re.IGNORECASE)
                and re.match(r"\s*/", suffix)
            )
            or re.search(r"/\s*$", prefix)
        ):
            # Slash-separated UI nouns under an enclosing removal request are
            # scope, not independent create/delete operations.
            continue
        if re.search(
            r"\b(?:must\s+not|should\s+not)\s+(?:(?:[\w-]+)\s+){0,8}$",
            prefix,
            flags=re.IGNORECASE,
        ):
            continue
        if re.search(
            r"\b(?:do\s+not|don't|never|не)\s+(?:(?:[\w-]+)\s+){0,8}$",
            prefix,
            flags=re.IGNORECASE,
        ):
            continue
        if kind in {"create", "update", "assign", "transition", "delete", "archive"}:
            if re.match(r"\s+no\b", suffix, flags=re.IGNORECASE):
                continue
        # ``records`` is overwhelmingly a collection noun in product briefs.
        # The verb forms that express capture remain available as ``record``
        # and ``recorded`` without turning every records/fields description
        # into an application create operation.
        if kind == "create" and matched == "records":
            continue
        if kind == "create" and matched in {"record", "records"}:
            suffix = clause[match.end():]
            if re.match(
                r"\s+(?:field|fields|id|identifier|metadata|details?)\b",
                suffix,
                flags=re.IGNORECASE,
            ):
                continue
            if re.search(
                r"\b(?:a|an|the|this|that|each|every|selected|current|existing|"
                r"application|attention|prototype)\s+$",
                prefix,
                flags=re.IGNORECASE,
            ):
                continue
        if kind == "update" and matched == "update":
            suffix = clause[match.end():]
            if re.search(r"\b(?:a|an|the|with)\s+$", prefix, flags=re.IGNORECASE):
                continue
            if re.match(
                r"\s+(?:available|policy|status|channel|version|settings?)\b",
                suffix,
                flags=re.IGNORECASE,
            ):
                continue
        if (kind == "create" and match.group(0).lower() in {"record", "records"}
            and mentions and mentions[-1][0] in _READ_OPERATIONS
            and not _JOB_SEPARATOR_PATTERN.search(clause, mentions[-1][1].end(), match.start())):
            continue
        if kind == "transition" and matched == "complete" and re.search(
            r"\b(?:a|an|the|this|that)\s*$",
            clause[:match.start()],
            flags=re.IGNORECASE,
        ):
            continue
        if kind == "transition" and matched.startswith("complete") and re.match(
            r"\s+(?:viable|usable|working|functional|production-ready|product|"
            r"application|app|prototype|solution|experience|version)\b",
            suffix,
            flags=re.IGNORECASE,
        ):
            # ``complete`` is an adjective in "smallest complete viable app".
            continue
        if kind == "inspect" and matched in {"view", "views"} and re.search(
            r"\b(?:has|have|with|contains?|exposes?)\s+exactly\s+"
            r"(?:\d+|one|two|three|four|five)\s+product\s+$",
            prefix,
            flags=re.IGNORECASE,
        ):
            # A product-view cardinality is a layout requirement, not a read job.
            continue
        if mentions and mentions[-1][0] == kind:
            previous = mentions[-1][1]
            if not _JOB_SEPARATOR_PATTERN.search(
                clause, previous.end(), match.start()
            ):
                continue
        mentions.append((kind, match))
    return mentions


def _trim_job_span(clause: str, start: int, end: int) -> tuple[int, int]:
    discard = " \t\r\n,;:-.!?"
    while start < end and clause[start] in discard:
        start += 1
    while end > start and clause[end - 1] in discard:
        end -= 1
    return start, end


def _atomic_job_spans(
    clause: str,
    mentions: list[tuple[str, re.Match[str]]],
    authoring_spans: list[tuple[int, int]],
) -> list[tuple[str, int, int]]:
    if not mentions:
        return []
    first_mention_start = mentions[0][1].start()
    segment_start = max(
        (
            end
            for start, end in authoring_spans
            if start <= first_mention_start and end <= first_mention_start
        ),
        default=0,
    )
    boundaries: list[tuple[int, int]] = []
    for (_previous_kind, previous), (_kind, current) in zip(
        mentions, mentions[1:]
    ):
        separators = list(
            _JOB_SEPARATOR_PATTERN.finditer(clause, previous.end(), current.start())
        )
        if separators:
            separator = separators[-1]
            boundaries.append((separator.start(), separator.end()))
        else:
            boundaries.append((current.start(), current.start()))

    result: list[tuple[str, int, int]] = []
    for index, (_kind, mention) in enumerate(mentions):
        segment_end = boundaries[index][0] if index < len(boundaries) else len(clause)
        start, end = _trim_job_span(clause, segment_start, segment_end)
        if start >= end or not (start <= mention.start() < end):
            start, end = mention.start(), mention.end()
        result.append((clause[start:end], start, end))
        if index < len(boundaries):
            segment_start = boundaries[index][1]
    return result


def _extract_operations(
    statement: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    operations: list[dict[str, Any]] = []
    jobs: list[dict[str, Any]] = []
    seen_operations: set[tuple[str, str]] = set()
    for clause, clause_start, _clause_end in _clauses(statement):
        if process_constraint_kind(clause):
            continue
        authoring_spans = _authoring_spans(clause)
        operation_exclusion_spans = [
            *authoring_spans,
            *(match.span() for match in _CAPTURE_ATTACHMENT_PATTERN.finditer(clause)),
        ]
        mentions = _operation_mentions(clause, operation_exclusion_spans)
        if not mentions:
            continue
        job_spans = _atomic_job_spans(clause, mentions, authoring_spans)
        for job_statement, job_start, job_end in job_spans:
            jobs.append(
                {
                    "id": f"job:{len(jobs) + 1:02d}",
                    "statement": job_statement,
                    "evidence": [
                        f"intent.statement#char={clause_start + job_start}:"
                        f"{clause_start + job_end}"
                    ],
                    "confidence": 0.95,
                }
            )
        for (kind, match), (job_statement, job_start, job_end) in zip(mentions, job_spans, strict=True):
            identity = (kind, job_statement)
            if identity in seen_operations:
                continue
            seen_operations.add(identity)
            kind_count = sum(item["kind"] == kind for item in operations)
            operation_start = clause_start + job_start
            operation_end = clause_start + job_end
            operations.append(
                {
                    "id": f"operation:{kind}" + (f":{kind_count + 1}" if kind_count else ""),
                    "kind": kind,
                    "statement": job_statement,
                    "source_clause": clause,
                    "target": _knowledge("unknown"),
                    "effect_scope": "read" if kind in _READ_OPERATIONS else "prototype",
                    "authority": "allowed" if kind in _READ_OPERATIONS else "unknown",
                    "evidence": [
                        f"intent.statement#char={operation_start}:{operation_end}"
                    ],
                }
            )
    return operations, jobs


def _extract_information_requirements(statement: str) -> list[dict[str, Any]]:
    requirements: list[dict[str, Any]] = []
    for match in _CAPTURE_ATTACHMENT_PATTERN.finditer(statement):
        requirements.append(
            {
                "id": f"information:{len(requirements) + 1:02d}",
                "kind": "attachment",
                "interaction": "capture",
                "statement": match.group(0).strip(),
                "evidence": [f"intent.statement#char={match.start()}:{match.end()}"],
                "confidence": 1.0,
            }
        )
    return requirements[:12]


def _extract_collection_requirements(statement: str) -> list[dict[str, Any]]:
    requirements: list[dict[str, Any]] = []
    for clause, start, end in _clauses(statement):
        if not _REPEATED_COLLECTION_PATTERN.search(clause):
            continue
        requirements.append(
            {
                "id": f"collection:{len(requirements) + 1:02d}",
                "kind": "repeated_collection",
                "interaction": (
                    "capture_each"
                    if _PER_ITEM_CAPTURE_PATTERN.search(clause)
                    else "present"
                ),
                "statement": clause,
                "evidence": [f"intent.statement#char={start}:{end}"],
                "confidence": 1.0,
            }
        )
    return requirements[:12]


def _extract_residual_requirements(statement: str) -> list[dict[str, Any]]:
    """Keep explicit clauses that deterministic interpretation cannot classify.

    These are evidence-bearing requirements, not inferred domain concepts. A
    later schema-constrained stage may classify them, but cannot silently drop
    them while producing the Prototype.
    """

    requirements: list[dict[str, Any]] = []
    for clause, clause_start, _clause_end in _clauses(statement):
        authoring_spans = _authoring_spans(clause)
        value = _without_spans(clause, authoring_spans)
        if not value:
            continue
        value_start = clause.find(value)
        if value_start < 0:
            continue
        process_kind = process_constraint_kind(value)
        if not process_kind and _operation_mentions(
            clause,
            [
                *authoring_spans,
                *(match.span() for match in _CAPTURE_ATTACHMENT_PATTERN.finditer(clause)),
            ],
        ):
            continue
        if _CAPTURE_ATTACHMENT_PATTERN.search(value):
            continue
        if _REPEATED_COLLECTION_PATTERN.search(value):
            continue
        if (
            not process_kind
            and _REPRESENTATIVE_STATE_SIGNAL_PATTERN.search(_state_signal_text(value))
            and not _NON_STATE_CONTINUITY_PATTERN.search(value)
            and not re.search(r"\b(?:реалистич\w*\s+данн\w*|realistic\s+data)\b", value, re.IGNORECASE)
        ):
            continue
        start = clause_start + value_start
        end = start + len(value)
        requirements.append(
            {
                "id": f"residual:{len(requirements) + 1:02d}",
                "statement": value,
                "evidence": [f"intent.statement#char={start}:{end}"],
                "confidence": 1.0,
            }
        )
    return requirements


def _state_signal_text(value: str) -> str:
    # Resource utilization is information, not the UI's loading/busy state.
    # Mask only these noun phrases, retaining offsets and any real state such
    # as "CPU utilization is high and the server is offline" in the same clause.
    return re.sub(r"\b(?:загрузк\w*\s+(?:cpu|процессор\w*)|занятост\w*\s+(?:диск\w*|hdd|ssd|памят\w*))\b",
        lambda match: " " * len(match.group()), value, flags=re.IGNORECASE)


def _extract_representative_states(
    statement: str, jobs: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    values: list[str] = []
    seen: set[str] = set()

    def append(value: str) -> None:
        normalized = str(value or "").strip(" \t\r\n,;:-.!?")
        key = normalized.casefold()
        if normalized and key not in seen:
            seen.add(key)
            values.append(normalized)

    for pattern in _WORKFLOW_STATES_PATTERNS:
        for match in pattern.finditer(statement):
            raw = match.group("states")
            if (
                re.search(r"\b(?:fixtures?|definitions?)\b", raw, re.IGNORECASE)
                and not _REPRESENTATIVE_STATE_SIGNAL_PATTERN.search(raw)
            ):
                continue
            states = [
                item.strip(" \t\r\n,;:-")
                for item in re.split(r",|\band\b|\bи\b", raw, flags=re.IGNORECASE)
                if item.strip(" \t\r\n,;:-")
            ]
            if len(states) >= 2:
                for state in states:
                    append(state)

    explicit_state_spans: list[tuple[int, int]] = []
    for match in _EXPLICIT_STATE_LIST_PATTERN.finditer(statement):
        explicit_state_spans.append(match.span())
        raw_states = match.group("states")
        with_suffix = re.search(
            r"\bwith\s+(?P<states>[^;.!?]+)$", raw_states, flags=re.IGNORECASE
        )
        if with_suffix and _EXPLICIT_STATE_ITEM_PATTERN.search(
            with_suffix.group("states")
        ):
            raw_states = with_suffix.group("states")
        parts = [
            item.strip(" \t\r\n,;:-")
            for item in re.split(r",|\band\b|\bи\b", raw_states, flags=re.IGNORECASE)
            if item.strip(" \t\r\n,;:-")
        ]
        for part in parts:
            if _EXPLICIT_STATE_ITEM_PATTERN.search(part):
                normalized_part = re.sub(
                    r"^.{1,160}\bwith\s+(?=(?:progress|processing|failure|error|"
                    r"loading|empty|ready|pending|delivery)\b)",
                    "",
                    part,
                    flags=re.IGNORECASE,
                )
                append(
                    re.sub(
                        r"^(?:clear|deterministic|named)\s+",
                        "",
                        normalized_part,
                        flags=re.IGNORECASE,
                    )
                )

    state_jobs = []
    for item in jobs or []:
        state_job = str(item.get("statement") or "")
        evidence = list(item.get("evidence") or [])
        evidence_span = None
        if evidence and str(evidence[0]).startswith("intent.statement#char="):
            try:
                start, end = str(evidence[0]).removeprefix(
                    "intent.statement#char="
                ).split(":", 1)
                evidence_span = (int(start), int(end))
            except (TypeError, ValueError):
                evidence_span = None
        covered_by_explicit_list = bool(
            evidence_span
            and any(
                span_start <= evidence_span[0] and evidence_span[1] <= span_end
                for span_start, span_end in explicit_state_spans
            )
        )
        if (
            not covered_by_explicit_list
            and _REPRESENTATIVE_STATE_SIGNAL_PATTERN.search(state_job)
            and not _NON_STATE_CONTINUITY_PATTERN.search(state_job)
            and not process_constraint_kind(state_job)
            and not any(
                pattern.search(state_job) for pattern in _WORKFLOW_STATES_PATTERNS
            )
        ):
            state_jobs.append(state_job)
    for state_job in state_jobs:
        append(state_job)

    for clause, clause_start, clause_end in _clauses(statement):
        if any(
            clause_start <= span_start and span_end <= clause_end
            for span_start, span_end in explicit_state_spans
        ):
            continue
        value = _without_spans(clause, _authoring_spans(clause))
        if not value or not _REPRESENTATIVE_STATE_SIGNAL_PATTERN.search(_state_signal_text(value)):
            continue
        if (
            process_constraint_kind(value)
            or _NON_STATE_CONTINUITY_PATTERN.search(value)
            or re.search(
            r"\b(?:no\s+(?:horizontal|vertical)\s+overflow|"
            r"no\s+folders?/|without\s+expanding\s+the\s+product|"
            r"do\s+not\s+render\s+a\s+repeated)\b",
            value,
            flags=re.IGNORECASE,
            )
        ):
            continue
        if any(state_job in value for state_job in state_jobs):
            continue
        if any(pattern.search(value) for pattern in _WORKFLOW_STATES_PATTERNS):
            continue
        signals = list(_REPRESENTATIVE_STATE_SIGNAL_PATTERN.finditer(value))
        split_values: list[str] = []
        if len(signals) > 1:
            for signal, following in zip(signals, signals[1:]):
                separators = list(
                    _JOB_SEPARATOR_PATTERN.finditer(
                        value, signal.end(), following.start()
                    )
                )
                if separators:
                    split_values.append(value[signal.start() : separators[-1].start()])
            if split_values:
                split_values.append(value[signals[-1].start() :])
        for state_value in split_values or [value]:
            append(state_value)

    if values:
        return _knowledge(
            "known",
            values[:12],
            evidence=["intent.statement"],
            confidence=0.9 if len(values) >= 2 else 0.8,
        )
    return _knowledge("unknown")


def capture_intent(
    statement: str,
    *,
    locale: str | None = None,
    source: Mapping[str, Any] | None = None,
    project_ref: str | None = None,
    change_ref: str | None = None,
    authority: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Capture the exact user statement without interpreting product semantics."""

    text = str(statement or "").strip()
    if not text:
        raise ValueError("Builder intent statement is required")
    source_value = {
        "kind": str(dict(source or {}).get("kind") or "chat").strip() or "chat"
    }
    for key in ("ref", "turn_id"):
        token = str(dict(source or {}).get(key) or "").strip()
        if token:
            source_value[key] = token
    authority_value = {
        "runtime_scope": "prototype",
        "external_effects": "unknown",
        "destructive_effects": "unknown",
        **dict(authority or {}),
    }
    unsigned: dict[str, Any] = {
        "schema": INTENT_SCHEMA,
        "statement": text,
        "locale": _locale(locale, text),
        "source": source_value,
        "scope": {
            "project_ref": str(project_ref or "").strip() or None,
            "change_ref": str(change_ref or "").strip() or None,
        },
        "explicit_refs": sorted(set(_REF_PATTERN.findall(text))),
        "authority": authority_value,
    }
    digest = _digest(unsigned)
    result = {
        **unsigned,
        "intent_id": f"intent:{digest.removeprefix('sha256:')[:24]}",
        "digest": digest,
    }
    _validate("builder.intent.v1.schema.json", result)
    return result


def _validated_interface_context(value: Mapping[str, Any]) -> dict[str, Any]:
    context = copy.deepcopy(dict(value))
    schema = _validator("builder.prototype_brief.v1.schema.json").schema
    Draft202012Validator(
        {"$ref": "#/$defs/interfaceContext", "$defs": schema["$defs"]}
    ).validate(context)

    viewports = {str(item["id"]): item for item in context["viewports"]}
    if len(viewports) != len(context["viewports"]):
        raise ValueError("Prototype interface context viewport ids must be unique")
    for viewport_id, viewport in viewports.items():
        calculated = (
            int(viewport["viewport_width_px"])
            - int(viewport["shell_reserved_px"])
            - 2 * int(viewport["page_gutter_px"])
        )
        if calculated != int(viewport["usable_width_px"]):
            raise ValueError(
                f"Prototype interface viewport {viewport_id!r} usable_width_px "
                f"must equal viewport width minus shell and both gutters ({calculated})"
            )

    if "functional_surface_refs" in context:
        from adaos.services.ui_component_contracts import load_workspace_component_contract,workspace_profile_version
        declared = set(context["functional_surface_refs"])
        version=workspace_profile_version(declared,activity=context["layout"].get("activity") or False,
                                          composition=context["layout"].get("workspace"))
        if not declared <= set(context["capability_refs"]) & set(load_workspace_component_contract(version)["surface_mappings"]):
            raise ValueError("Prototype functional surfaces require explicitly admitted capability contracts")
    if context.get("functional_only"):
        if not context.get("functional_surface_refs") or context.get("initial_selection") is not None:
            raise ValueError("Functional-only workspaces require explicit surface refs and no resource selection")
        composition = context["layout"].get("workspace") or {}
        if any(not member["ref"].startswith(("surface:", "group:")) for group in composition.get("groups") or []
               for member in group["members"]):
            raise ValueError("Functional-only workspace groups cannot reference resource views")
    regions = context["layout"]["regions"]
    region_ids = [str(region["id"]) for region in regions]
    if len(region_ids) != len(set(region_ids)):
        raise ValueError("Prototype interface context region ids must be unique")
    for region in regions:
        bounded = [
            int(value)
            for value in (
                region.get("min_px"),
                region.get("preferred_px"),
                region.get("max_px"),
            )
            if value is not None
        ]
        if bounded != sorted(bounded):
            raise ValueError(
                f"Prototype interface region {region['id']!r} requires "
                "min_px <= preferred_px <= max_px"
            )

    region_by_id = {str(region["id"]): region for region in regions}
    workspace = context["layout"].get("workspace")
    from adaos.services.builder.semantic_workspace import workspace_layout_findings
    from adaos.services.builder.semantic_activity import activity_layout_findings, moment_members
    findings = workspace_layout_findings(context["layout"]) + activity_layout_findings(context["layout"])
    if findings:
        raise ValueError("Prototype interface composition is invalid: " + findings[0]["detail"])
    if context.get("functional_only") and context["layout"].get("activity"):
        if any(ref.startswith("view:") for moment in context["layout"]["activity"]["moments"]
               for _, members in moment_members(moment) for ref in members):
            raise ValueError("Functional-only activity cannot reference resource views")
    if context.get("authority") == "admitted_prototype_design":
        from adaos.services.builder.activity_design_proposal import validate_admitted_context
        validate_admitted_context(context)
    budgets = context.get("region_content_budgets") or []
    budget_refs = [str(item["region_ref"]) for item in budgets]
    if len(budget_refs) != len(set(budget_refs)):
        raise ValueError(
            "Prototype interface context region content budget refs must be unique"
        )
    unknown_budget_refs = sorted(set(budget_refs) - set(region_by_id))
    if unknown_budget_refs:
        raise ValueError(
            "Prototype interface context content budgets reference unknown regions: "
            f"{unknown_budget_refs}"
        )
    for budget in budgets:
        region = region_by_id[str(budget["region_ref"])]
        outer_width = (
            int(region["max_px"])
            if region.get("max_px") is not None
            else int(region.get("preferred_px") or region.get("min_px") or 0)
            if float(region.get("grow") or 0) == 0
            else None
        )
        if outer_width is not None and int(budget["wide_inner_width_px"]) > outer_width:
            raise ValueError(
                "Prototype interface content budget inner width exceeds region "
                f"{budget['region_ref']!r} outer width"
            )

    wide = viewports.get("wide")
    if wide is not None:
        mode_sets = [set(region_ids)]
        if workspace and workspace["mode_switcher"]:
            mode_sets = [set(mode["region_refs"]) for mode in workspace["mode_switcher"]["modes"]]
        required_width = 0
        for active in mode_sets:
            pane_regions = [region for region in regions if region["wide"] == "pane" and region["id"] in active
                            and (workspace is None or region["role"] not in {"toolbar", "status", "commands"})]
            required_width = max(required_width, sum(
                int(
                    region.get("min_px")
                    if float(region.get("grow") or 0) > 0
                    else region.get("preferred_px") or region.get("min_px") or 0
                )
                for region in pane_regions
            ) + max(0, len(pane_regions) - 1) * int(wide["region_gap_px"]))
        if required_width > int(wide["usable_width_px"]):
            raise ValueError(
                "Prototype interface region budget exceeds the wide viewport: "
                f"required {required_width}px, available {wide['usable_width_px']}px"
            )
    return context


def compile_prototype_brief(
    intent: Mapping[str, Any] | str,
    *,
    interface_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile only explicit, deterministic facts and preserve unknown fields."""

    captured = (
        capture_intent(intent)
        if isinstance(intent, str)
        else copy.deepcopy(dict(intent))
    )
    _validate("builder.intent.v1.schema.json", captured)
    statement = str(captured["statement"])
    statement, exclusions = partition_intent_scope(statement)
    operations, jobs = _extract_operations(statement)
    information_requirements = _extract_information_requirements(statement)
    collection_requirements = _extract_collection_requirements(statement)
    residual_requirements = _extract_residual_requirements(statement)
    responsive = (
        _knowledge(
            "known",
            "explicitly requested",
            evidence=["intent.statement"],
            confidence=1.0,
        )
        if _RESPONSIVE_PATTERN.search(statement)
        else _knowledge("unknown")
    )
    accessibility = (
        _knowledge(
            "known",
            "explicitly requested",
            evidence=["intent.statement"],
            confidence=1.0,
        )
        if _ACCESSIBILITY_PATTERN.search(statement)
        else _knowledge("unknown")
    )
    unresolved = ["outcome", "actors", "entities", "content_volume"]
    if responsive["state"] == "unknown":
        unresolved.append("responsive")
    if accessibility["state"] == "unknown":
        unresolved.append("accessibility")
    if not operations:
        unresolved.append("operations")
    unsigned: dict[str, Any] = {
        "schema": PROTOTYPE_BRIEF_SCHEMA,
        "intent_ref": captured["intent_id"],
        "intent_digest": captured["digest"],
        "problem": _knowledge(
            "known", str(captured["statement"]), evidence=["intent.statement"], confidence=1.0
        ),
        "outcome": _knowledge("unknown"),
        "actors": _knowledge("unknown"),
        "principal_jobs": jobs,
        "residual_requirements": residual_requirements,
        "exclusions": exclusions,
        "entities": _knowledge("unknown"),
        "information_requirements": information_requirements,
        "collection_requirements": collection_requirements,
        "operations": operations,
        "representative_states": _extract_representative_states(statement, jobs),
        "boundaries": {
            "data_effects": _knowledge(
                "known",
                "prototype_only",
                evidence=["intent.authority.runtime_scope"],
                confidence=1.0,
            ),
            "external_effects": _knowledge(
                "known",
                captured["authority"]["external_effects"],
                evidence=["intent.authority.external_effects"],
                confidence=1.0,
            ),
            "destructive_effects": _knowledge(
                "known",
                captured["authority"]["destructive_effects"],
                evidence=["intent.authority.destructive_effects"],
                confidence=1.0,
            ),
        },
        "constraints": {
            "locale": _knowledge(
                "known", captured["locale"], evidence=["intent.locale"], confidence=1.0
            ),
            "responsive": responsive,
            "accessibility": accessibility,
            "content_volume": _knowledge("unknown"),
        },
        "assumptions": [],
        "open_questions": [],
        "capability_gaps": [],
        "interpretation": {
            "mode": "deterministic_explicit",
            "confidence": 1.0 if operations else 0.5,
            "unresolved_fields": sorted(set(unresolved)),
        },
    }
    if interface_context is not None:
        unsigned["interface_context"] = _validated_interface_context(
            interface_context
        )
        if unsigned["interface_context"].get("authority") == "admitted_prototype_design":
            from adaos.services.builder.activity_design_proposal import validate_design_source
            validate_design_source(unsigned["interface_context"], captured)
    digest = _digest(unsigned)
    result = {
        **unsigned,
        "brief_id": f"brief:{digest.removeprefix('sha256:')[:24]}",
        "digest": digest,
    }
    _validate("builder.prototype_brief.v1.schema.json", result)
    return result


def _brief_evidence(brief: Mapping[str, Any], values: Any) -> list[str]:
    brief_ref = str(brief.get("brief_id") or "").strip()
    return [
        value if value.startswith("brief:") else f"{brief_ref}/{value}"
        for raw in values or []
        if (value := str(raw or "").strip())
    ]


def _stable_requirement_id(prefix: str, item: Mapping[str, Any]) -> str:
    identity = {
        key: item.get(key)
        for key in ("kind", "interaction", "statement")
        if item.get(key) is not None
    }
    return f"{prefix}:{_digest(identity).removeprefix('sha256:')[:12]}"


def _merge_requirement_list(
    briefs: list[dict[str, Any]], key: str, prefix: str
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for brief in briefs:
        for raw in brief.get(key) or []:
            if not isinstance(raw, Mapping):
                continue
            item = copy.deepcopy(dict(raw))
            stable_id = _stable_requirement_id(prefix, item)
            item["id"] = stable_id
            item["evidence"] = _brief_evidence(brief, item.get("evidence"))
            existing = merged.get(stable_id)
            if existing:
                item["evidence"] = list(
                    dict.fromkeys(
                        [
                            *list(existing.get("evidence") or []),
                            *list(item.get("evidence") or []),
                        ]
                    )
                )
                # Evidenced statements carry confidence, while operation
                # requirements intentionally do not.  The generic merger must
                # not invent a property rejected by the operation ABI merely
                # because the same operation appeared in two accepted turns.
                if "confidence" in existing or "confidence" in item:
                    item["confidence"] = max(
                        float(existing.get("confidence") or 0),
                        float(item.get("confidence") or 0),
                    )
            merged[stable_id] = item
    return list(merged.values())


def _merge_known_field(
    briefs: list[dict[str, Any]], path: tuple[str, ...]
) -> dict[str, Any]:
    selected: tuple[dict[str, Any], Mapping[str, Any]] | None = None
    for brief in briefs:
        value: Any = brief
        for key in path:
            value = value.get(key) if isinstance(value, Mapping) else None
        if isinstance(value, Mapping) and value.get("state") == "known":
            selected = (brief, value)
    if selected is None:
        return _knowledge("unknown")
    brief, value = selected
    result = copy.deepcopy(dict(value))
    result["evidence"] = _brief_evidence(brief, value.get("evidence"))
    return result


def _merge_representative_states(briefs: list[dict[str, Any]]) -> dict[str, Any]:
    values: list[Any] = []
    evidence: list[str] = []
    confidence = 0.0
    for brief in briefs:
        state = brief.get("representative_states")
        if not isinstance(state, Mapping) or state.get("state") != "known":
            continue
        raw_values = state.get("value")
        candidates = raw_values if isinstance(raw_values, list) else [raw_values]
        for value in candidates:
            if value not in (None, "") and value not in values:
                values.append(copy.deepcopy(value))
        evidence.extend(_brief_evidence(brief, state.get("evidence")))
        confidence = max(confidence, float(state.get("confidence") or 0))
    if not values:
        return _knowledge("unknown")
    return _knowledge(
        "known",
        values,
        evidence=list(dict.fromkeys(evidence)),
        confidence=confidence or 1.0,
    )


def merge_prototype_briefs(*values: Mapping[str, Any]) -> dict[str, Any]:
    """Merge accepted turn Briefs into one content-addressed project Brief."""

    briefs = [copy.deepcopy(dict(value)) for value in values if value]
    if not briefs:
        raise ValueError("At least one Prototype Brief is required")
    for brief in briefs:
        _validate("builder.prototype_brief.v1.schema.json", brief)
    unique = list({str(brief["digest"]): brief for brief in briefs}.values())
    if len(unique) == 1:
        return unique[0]
    briefs = unique
    current = briefs[-1]
    if current.get("task_contract"):
        prior_contract = briefs[-2].get("task_contract")
        if not prior_contract or current["task_contract"].get("previous_digest") != _digest(prior_contract):
            raise ValueError("Interpreted task history must explicitly admit the prior requirement ledger")
        # The new contract already carries the active ledger and supersession.
        # Union would reactivate requirements the user explicitly replaced.
        return current
    if any(brief.get("task_contract") for brief in briefs[:-1]):
        raise ValueError("An interpreted task requires source-linked interpretation of its next turn")

    operations = _merge_requirement_list(briefs, "operations", "operation")
    unsigned: dict[str, Any] = {
        "schema": PROTOTYPE_BRIEF_SCHEMA,
        "intent_ref": current["intent_ref"],
        "intent_digest": current["intent_digest"],
        "problem": _merge_known_field(briefs, ("problem",)),
        "outcome": _merge_known_field(briefs, ("outcome",)),
        "actors": _merge_known_field(briefs, ("actors",)),
        "principal_jobs": _merge_requirement_list(
            briefs, "principal_jobs", "job"
        ),
        "residual_requirements": _merge_requirement_list(
            briefs, "residual_requirements", "residual"
        ),
        "exclusions": _merge_requirement_list(briefs, "exclusions", "exclusion"),
        "entities": _merge_known_field(briefs, ("entities",)),
        "information_requirements": _merge_requirement_list(
            briefs, "information_requirements", "information"
        ),
        "collection_requirements": _merge_requirement_list(
            briefs, "collection_requirements", "collection"
        ),
        "operations": operations,
        "representative_states": _merge_representative_states(briefs),
        "boundaries": {
            key: _merge_known_field(briefs, ("boundaries", key))
            for key in ("data_effects", "external_effects", "destructive_effects")
        },
        "constraints": {
            key: _merge_known_field(briefs, ("constraints", key))
            for key in ("locale", "responsive", "accessibility", "content_volume")
        },
        "assumptions": _merge_requirement_list(briefs, "assumptions", "assumption"),
        "open_questions": _merge_requirement_list(
            briefs, "open_questions", "question"
        ),
        "capability_gaps": _merge_requirement_list(
            briefs, "capability_gaps", "gap"
        ),
        "interpretation": {
            "mode": (
                "model_assisted"
                if any(
                    brief.get("interpretation", {}).get("mode") == "model_assisted"
                    for brief in briefs
                )
                else "deterministic_explicit"
            ),
            "confidence": min(
                float(brief.get("interpretation", {}).get("confidence") or 0)
                for brief in briefs
            ),
            "unresolved_fields": sorted(
                {
                    str(field)
                    for brief in briefs
                    for field in brief.get("interpretation", {}).get(
                        "unresolved_fields", []
                    )
                    if str(field).strip()
                }
            ),
        },
    }
    interface_context = next(
        (
            brief["interface_context"]
            for brief in reversed(briefs)
            if isinstance(brief.get("interface_context"), Mapping)
        ),
        None,
    )
    if interface_context is not None:
        unsigned["interface_context"] = _validated_interface_context(
            interface_context
        )
    if operations:
        unsigned["interpretation"]["unresolved_fields"] = [
            field
            for field in unsigned["interpretation"]["unresolved_fields"]
            if field != "operations"
        ]
    digest = _digest(unsigned)
    result = {
        **unsigned,
        "brief_id": f"brief:{digest.removeprefix('sha256:')[:24]}",
        "digest": digest,
    }
    _validate("builder.prototype_brief.v1.schema.json", result)
    return result


__all__ = [
    "INTENT_SCHEMA",
    "PROTOTYPE_BRIEF_SCHEMA",
    "capture_intent",
    "compile_prototype_brief",
    "merge_prototype_briefs",
]
