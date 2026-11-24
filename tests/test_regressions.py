"""Regression tests for timezone-aware quiet hours, word-boundary filters, digest, LLM Ollama and Telegram escaping."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio

from aiogram.exceptions import TelegramNetworkError
from aiogram.types import Message
from app.config import ConfigManager, LLMConfig, reset_env_cache
from app.core.engine import Engine
from app.main import _supervise, create_services
from app.models import QuietHours, ScoringResult, ScoreComponents, UserFilters, utcnow
from app.processing.filters import HardFilter
from app.processing.llm_analyzer import LLMAnalyzer, template_proposal
from app.processing.scorer import readiness_label
from app.sources.base import BaseSourceAdapter
from app.sources.http_client import HttpClient
from app.storage.database import Database
from app.storage.orm import Job, Notification
from app.storage.repository import Repository
from app.telegram.handlers.job_actions import cb_proposal
from app.telegram.notifier import Notifier


@pytest_asyncio.fixture
async def repo(tmp_path):
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'reg.db').as_posix()}")
    await db.init()
    yield Repository(db.session_factory), db
    await db.dispose()


def test_quiet_hours_uses_local_timezone() -> None:
    quiet = QuietHours(enabled=True, start="00:00", end="08:00")
    # 22:00 UTC == 01:00 MSK (quiet active in Europe/Moscow, NOT in UTC)
    utc_22 = datetime(2026, 11, 17, 22, 0, tzinfo=timezone.utc)
    assert quiet.is_active(now=utc_22, tz_name="Europe/Moscow") is True
    assert quiet.is_active(now=utc_22, tz_name="UTC") is False

    # 05:30 UTC == 08:30 MSK (quiet ended in Europe/Moscow)
    utc_0530 = datetime(2026, 11, 17, 5, 30, tzinfo=timezone.utc)
    assert quiet.is_active(now=utc_0530, tz_name="Europe/Moscow") is False


def test_hard_filter_word_boundaries(make_job) -> None:
    flt = HardFilter(UserFilters(exclude_keywords=["ставки", "18+"], include_keywords=[]))
    # "доставки" must NOT be blocked by "ставки"
    delivery = make_job(title="Калькулятор доставки товаров", description="Сделать расчёт стоимости доставки.")
    assert flt.check(delivery).passed is True

    # Real "ставки" MUST be blocked
    betting = make_job(title="Парсер линии", description="Нужен парсер для ставок на спорт и ставки онлайн")
    assert flt.check(betting).passed is False

    # "18+" still works
    adult = make_job(title="Контент 18+", description="Оформление канала 18+")
    assert flt.check(adult).passed is False

    # "бот" must NOT match inside "разработка"
    inc = HardFilter(UserFilters(include_keywords=["бот"]))
    site = make_job(title="Разработка сайта", description="Создание корпоративного сайта.")
    assert inc.check(site).passed is False
    bot_job = make_job(title="Нужен телеграм-ботов разработчик", description="Сделать телеграм-бота на Python")
    assert inc.check(bot_job).passed is True


def test_readiness_label_direction(make_job) -> None:
    easy = make_job(title="Парсер каталога", description="Простой скрипт парсера на Python.")
    hard = make_job(
        title="Highload ERP система",
        description="Разработка высоконагруженной ERP и блокчейн платформы с микросервисами. " * 25,
    )
    assert readiness_label(easy) == "простая"
    assert readiness_label(hard) == "сложная"


def test_parse_russian_dates_and_compound_relative() -> None:
    dt_ru = BaseSourceAdapter.parse_datetime("05.11.2026 в 09:33", tz_name="Europe/Moscow")
    assert dt_ru is not None
    assert dt_ru.month == 11 and dt_ru.day == 5
    assert dt_ru.hour == 6 and dt_ru.minute == 33  # 09:33 MSK == 06:33 UTC

    dt_word = BaseSourceAdapter.parse_datetime("17 ноября 2026")
    assert dt_word is not None
    assert dt_word.month == 11 and dt_word.day == 17

    ref = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)
    rel = BaseSourceAdapter.parse_relative_datetime("1 час 15 минут назад", now=ref)
    assert rel == ref - timedelta(minutes=75)


def test_extract_proposals_handles_zero_and_ignores_dates() -> None:
    assert BaseSourceAdapter.extract_proposals("нет ответов") == 0
    assert BaseSourceAdapter.extract_proposals("Откликов нет") == 0
    assert BaseSourceAdapter.extract_proposals("Крайний срок приема заявок: 27.11.2026") is None
    assert BaseSourceAdapter.extract_proposals("10 отзывов о заказчике") is None
    assert BaseSourceAdapter.extract_proposals("3 отклика") == 3


async def test_local_ollama_available_without_api_key(make_job) -> None:
    cfg = LLMConfig(enabled=True, base_url="http://localhost:11434/v1", model="llama3", api_key="")
    assert cfg.available is True

    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"easiness_score": 8, "price_fairness_score": 8, "clarity_score": 8, "scam_or_toxic_risk": "low", "estimated_time": "2 часа", "summary_ru": "Ок", "red_flags": [], "draft_proposal": "Привет"}'
                        }
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        analyzer = LLMAnalyzer(cfg, client=client)
        res = await analyzer.analyze(make_job())
        assert res is not None and res.easiness_score == 8
        assert "authorization" not in {k.lower() for k in captured_headers}


async def test_digest_candidates_respects_min_score_and_due_notifications_no_starve(repo, make_job) -> None:
    repository, database = repo
    low = make_job(source="kwork", external_id="low", status="open")
    high = make_job(source="kwork", external_id="high", status="open")
    await repository.upsert_job(low, ScoringResult(base_score=30, total_score=30, components=ScoreComponents()))
    await repository.upsert_job(high, ScoringResult(base_score=80, total_score=80, components=ScoreComponents()))

    candidates = await repository.digest_candidates(limit=10, max_proposals=5, min_score=55.0)
    assert [c.external_id for c in candidates] == ["high"]

    # Stage 1 waiting for 10m must NOT appear at 4m and starve stage 0 at 4m
    low_row = await repository.get_job_by_key("kwork", "low")
    high_row = await repository.get_job_by_key("kwork", "high")
    n1 = await repository.mark_notified(low_row.id, chat_id=1, message_id=10, score=30)
    n2 = await repository.mark_notified(high_row.id, chat_id=1, message_id=11, score=80)
    async with database.session() as session:
        s1 = await session.get(Notification, n1.id)
        s1.check_stage = 1
        s1.sent_at = utcnow() - timedelta(minutes=5)
        s2 = await session.get(Notification, n2.id)
        s2.check_stage = 0
        s2.sent_at = utcnow() - timedelta(minutes=4)
        await session.commit()

    due = await repository.due_notifications([3, 10, 30], limit=1)
    assert len(due) == 1
    assert due[0][0].id == n2.id


async def test_cross_post_updates_existing_notified_card(config_manager, repo, converter, make_job) -> None:
    repository, _db = repo
    refreshed_calls: list[tuple[int, list[str]]] = []

    class TrackingNotifier:
        async def submit(self, job, score, db_id, chat_ids=None) -> None:
            await repository.mark_notified(db_id, chat_id=1, message_id=777, score=score.total_score)

        async def refresh_card(self, notification, row, *, stale_reason=None, cross_posts=None) -> None:
            refreshed_calls.append((row.id, list(cross_posts or [])))

        async def send_health_alert(self, text: str) -> None:
            pass

    from tests.test_engine_flow import FakeAdapter, attach

    notifier = TrackingNotifier()
    engine = Engine(config_manager, repository, converter, notifier=notifier)
    a = FakeAdapter(
        "alpha",
        [
            make_job(source="alpha", external_id="seed"),
        ],
    )
    b = FakeAdapter("beta", [])
    attach(engine, a, b)
    await engine.initialize()
    await engine.scan_once(names=["alpha"])

    a.jobs = [
        make_job(
            source="alpha",
            external_id="a2",
            title="Нужен парсер каталога Avito",
            description="Собрать все карточки Avito и выгрузить в Excel. Python, requests, прокси.",
            published_at=utcnow(),
        )
    ]
    await engine.scan_once(names=["alpha"])

    b.jobs = [
        make_job(
            source="beta",
            external_id="b2",
            title="Нужен парсер каталога Avito",
            description="Собрать все карточки Avito и выгрузить в Excel. Python, requests, прокси.",
            published_at=utcnow(),
        )
    ]
    await engine.scan_once(names=["beta"])
    assert len(refreshed_calls) == 1
    assert refreshed_calls[0][1] == ["beta"]


async def test_cb_proposal_reuses_saved_draft_and_escapes_html(repo, make_job) -> None:
    repository, _db = repo
    job = make_job(source="kwork", external_id="99", title="Парсер <script> & API")
    row, _ = await repository.upsert_job(job)
    await repository.set_draft_proposal(row.id, "Готов <сделать> & быстро!")

    llm = MagicMock()
    llm.enabled = True
    llm.draft_proposal = AsyncMock(return_value="NEW")

    ctx = MagicMock()
    ctx.repo = repository
    ctx.llm = llm

    message = MagicMock(spec=Message)
    message.answer = AsyncMock()
    callback = MagicMock()
    callback.data = f"job:proposal:{row.id}"
    callback.answer = AsyncMock()
    callback.message = message

    await cb_proposal(callback, ctx)
    llm.draft_proposal.assert_not_called()
    sent_text = message.answer.call_args.args[0]
    assert "<script>" not in sent_text
    assert "&lt;script&gt;" in sent_text
    assert "&lt;сделать&gt; &amp; быстро!" in sent_text


def test_vibecoder_and_ai_creative_profile_filters(make_job) -> None:
    cfg = ConfigManager()
    flt = HardFilter(cfg.effective_filters())

    # Should PASS: bots, website creation/checks/edits, AI video/Veo, simple logos
    assert flt.check(make_job(title="Создать Telegram-бота для магазина", description="Бот на Python")).passed is True
    assert flt.check(make_job(title="Проверка сайта и доработка верстки", description="Найти баги и поправить CSS")).passed is True
    assert flt.check(make_job(title="Сгенерировать рекламный видеоролик через Veo", description="Нужно короткое AI видео 15 сек")).passed is True
    assert flt.check(make_job(title="Простой логотип и баннер", description="Нужен логотип для бренда")).passed is True

    # Should REJECT: offline camera filming, leadgen, construction, chat operator, 1C
    assert flt.check(make_job(title="Съемка видеороликов для клиники в Москве", description="Выезд оператора с камерой")).passed is False
    assert flt.check(make_job(title="Найти клиента для разработки Телеграм бота", description="Оплата за лид")).passed is False
    assert flt.check(make_job(title="Вентфасад, срочная работа", description="Чертежи стадии П")).passed is False
    assert flt.check(make_job(title="Доработать расширение 1С срочно", description="1С Бухгалтерия")).passed is False


def test_adaptive_template_proposal_by_task_type(make_job) -> None:
    video = template_proposal(make_job(title="Сделать видеоролик Reels", description="Нужен короткий ролик"))
    logo = template_proposal(make_job(title="Создать логотип", description="Простой логотип для бренда"))
    code = template_proposal(make_job(title="Доработка сайта на Python", description="Исправить баг"))
    assert "кадрам" in video
    assert "концепта" in logo
    assert "работоспособность" in code


async def test_http_client_cache_is_bounded_lru() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("If-None-Match") == "e-1":
            return httpx.Response(304)
        idx = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, text=f"body-{idx}", headers={"ETag": f"e-{idx}"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as raw_client:
        http = HttpClient(client=raw_client, max_cache_entries=2)
        await http.get("https://example.test/1", min_interval=0.0)
        await http.get("https://example.test/2", min_interval=0.0)
        # Touch /1 again -> 304 moves /1 to MRU so /2 becomes LRU
        res1 = await http.get("https://example.test/1", min_interval=0.0)
        assert res1.from_cache is True and res1.text == "body-1"
        await http.get("https://example.test/3", min_interval=0.0)

        assert list(http._cache.keys()) == [
            "https://example.test/1",
            "https://example.test/3",
        ]


async def test_cleanup_old_jobs_removes_only_stale_unnotified_noise(repo, make_job) -> None:
    repository, database = repo
    old_ts = utcnow() - timedelta(days=40)

    noise = make_job(source="kwork", external_id="noise-old")
    fresh_hidden = make_job(source="kwork", external_id="noise-fresh")
    notified = make_job(source="kwork", external_id="kept-notified")
    with_fb = make_job(source="kwork", external_id="kept-fb")

    r_noise, _ = await repository.upsert_job(noise)
    r_fresh, _ = await repository.upsert_job(fresh_hidden)
    r_notified, _ = await repository.upsert_job(notified)
    r_fb, _ = await repository.upsert_job(with_fb)

    await repository.mark_notified(r_notified.id, chat_id=1, message_id=10, score=70.0)
    await repository.add_feedback(r_fb.id, user_id=1, value=-1)

    async with database.session() as session:
        for job_id in (r_noise.id, r_notified.id, r_fb.id):
            row = await session.get(Job, job_id)
            row.is_hidden = True
            row.first_seen_at = old_ts
            row.last_seen_at = old_ts
        row_fresh = await session.get(Job, r_fresh.id)
        row_fresh.is_hidden = True
        row_fresh.first_seen_at = old_ts
        # last_seen_at stays recent -> still in feed, must NOT be deleted
        await session.commit()

    deleted = await repository.cleanup_old_jobs(days=30)
    assert deleted == 1
    assert await repository.get_job_by_key("kwork", "noise-old") is None
    assert await repository.get_job_by_key("kwork", "noise-fresh") is not None
    assert await repository.get_job_by_key("kwork", "kept-notified") is not None
    assert await repository.get_job_by_key("kwork", "kept-fb") is not None


async def test_create_services_forwards_global_http_proxy(monkeypatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    reset_env_cache()
    try:
        args = SimpleNamespace(dry_run=True, no_bot=True, once=True, sources="", log_level="INFO")
        services = await create_services(args)
        try:
            assert services.engine.http.proxy == "http://127.0.0.1:8888"
            assert services.engine._browser is not None
            assert services.engine._browser.proxy == "http://127.0.0.1:8888"
        finally:
            await services.close()
    finally:
        reset_env_cache()




async def test_supervise_restarts_crashed_task_until_clean_exit() -> None:
    calls = {"n": 0}

    async def flaky() -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("boom")

    await _supervise("flaky", flaky, min_delay=0.01, max_delay=0.02)
    assert calls["n"] == 3


async def test_notifier_retries_on_network_error_then_delivers() -> None:
    attempts = {"n": 0}

    class FlakyBot:
        async def send_message(self, **kwargs):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise TelegramNetworkError(method=MagicMock(), message="net down")
            return SimpleNamespace(message_id=42)

    notifier = Notifier(FlakyBot(), MagicMock(), lambda: UserFilters(), chat_ids={1}, throttle_seconds=0)
    notifier.SEND_RETRY_DELAYS = (0.0, 0.01, 0.01, 0.01)
    message = await notifier._send(1, "hello")
    assert message.message_id == 42
    assert attempts["n"] == 3


async def test_notifier_gives_up_after_all_retries() -> None:
    class DeadBot:
        async def send_message(self, **kwargs):
            raise TelegramNetworkError(method=MagicMock(), message="net down")

    notifier = Notifier(DeadBot(), MagicMock(), lambda: UserFilters(), chat_ids={1}, throttle_seconds=0)
    notifier.SEND_RETRY_DELAYS = (0.0, 0.01)
    with pytest.raises(TelegramNetworkError):
        await notifier._send(1, "hello")


async def test_freelancehunt_rss_ignores_uniform_dummy_zero_comments_and_strips_utm(
    make_config, stub_factory, converter, monkeypatch
) -> None:
    from app.sources.native.freelancehunt import FreelanceHuntAdapter

    monkeypatch.delenv("FREELANCEHUNT_TOKEN", raising=False)
    rss = """<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0" xmlns:slash="http://purl.org/rss/1.0/modules/slash/">
      <channel>
        <item><title>Сделать сайт 1 - 5000UAH</title><link>https://freelancehunt.com/project/p1/1001.html?utm_source=rss&amp;utm_medium=feed</link><description>Нужен сайт</description><slash:comments>0</slash:comments></item>
        <item><title>Сделать сайт 2 - 6000UAH</title><link>https://freelancehunt.com/project/p2/1002.html?utm_source=rss</link><description>Нужен бот</description><slash:comments>0</slash:comments></item>
        <item><title>Сделать сайт 3 - 7000UAH</title><link>https://freelancehunt.com/project/p3/1003.html</link><description>Нужен логотип</description><slash:comments>0</slash:comments></item>
      </channel>
    </rss>""".encode("utf-8")
    cfg = make_config(
        name="freelancehunt",
        kind="freelancehunt",
        token_env="FREELANCEHUNT_TOKEN",
        params={"fallback_rss": "https://freelancehunt.com/projects.rss"},
    )
    http = stub_factory({"https://freelancehunt.com/projects.rss": rss})
    jobs = await FreelanceHuntAdapter(cfg, http, converter).fetch_listing()
    assert len(jobs) == 3
    assert all(j.proposals_count is None for j in jobs)
    assert jobs[0].url == "https://freelancehunt.com/project/p1/1001.html"


def test_include_regex_word_boundaries_reject_raboty_v_vk(make_job) -> None:
    cfg = ConfigManager()
    flt = HardFilter(cfg.effective_filters())
    vk_curator = make_job(
        title="Куратор отвечать на входящие заявки в соц.сетях",
        description="Нужен куратор для работы в ВК. Отвечать на входящие сообщения по шаблонам.",
    )
    tiktok_subs = make_job(
        title="Подписчики ТикТок",
        description="Нужно увеличить подписчиков в тикток, боты да, живые не нужны.",
    )
    real_vk_bot = make_job(
        title="Разработать бота для ВК",
        description="Нужен чат-бот в ВК на Python с интеграцией API.",
    )
    assert flt.check(vk_curator).passed is False
    assert flt.check(tiktok_subs).passed is False
    assert flt.check(real_vk_bot).passed is True


async def test_source_overrides_persist_across_engine_restart(repo, converter, tmp_path) -> None:
    from app.config import SourceConfig

    repository, _db = repo
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "settings.yaml").write_text("filters:\n  min_budget_rub: 1000\n", encoding="utf-8")
    (cfg_dir / "sources.yaml").write_text(
        "sources:\n"
        "  - name: kwork\n    kind: kwork\n    enabled: true\n    interval_seconds: 60\n"
        "  - name: fl_ru\n    kind: fl_ru\n    enabled: true\n    interval_seconds: 90\n",
        encoding="utf-8",
    )

    eng1 = Engine(ConfigManager(cfg_dir), repository, converter)
    await eng1.initialize()
    assert await eng1.set_source_enabled("fl_ru", False) is True
    assert await eng1.set_source_interval("kwork", 180) is True
    await eng1.add_custom_source(
        SourceConfig(name="myrss", kind="rss", enabled=True, url="https://ex.test/rss", params={"url": "https://ex.test/rss"})
    )

    # Fresh ConfigManager + Engine (simulating Railway redeploy with clean YAML + persistent DB Volume)
    eng2 = Engine(ConfigManager(cfg_dir), repository, converter)
    await eng2.initialize()
    assert eng2.config.get_source("fl_ru").enabled is False
    assert eng2.config.get_source("kwork").interval_seconds == 180
    assert eng2.config.get_source("myrss") is not None
    assert eng2.config.get_source("myrss").enabled is True

    assert await eng2.remove_source("myrss") is True
    eng3 = Engine(ConfigManager(cfg_dir), repository, converter)
    await eng3.initialize()
    assert eng3.config.get_source("myrss") is None


async def test_recent_top_jobs_and_new_ui_keyboards(repo, make_job) -> None:
    from app.telegram.keyboards import (
        keywords_keyboard,
        presets_keyboard,
        proposal_keyboard,
        source_detail_keyboard,
        top_jobs_keyboard,
    )

    repository, _db = repo
    j1 = make_job(source="kwork", external_id="t1", status="open", proposals_count=1)
    j2 = make_job(source="fl_ru", external_id="t2", status="open", proposals_count=2)
    await repository.upsert_job(j1, ScoringResult(base_score=65, total_score=65, components=ScoreComponents()))
    await repository.upsert_job(j2, ScoringResult(base_score=88, total_score=88, components=ScoreComponents()))

    top = await repository.recent_top_jobs(limit=5, hours=24, min_score=50.0)
    assert [r.external_id for r in top] == ["t2", "t1"]

    kw_kb = keywords_keyboard("include", [f"kw{i}" for i in range(25)], page=1, per_page=12)
    kw_data = [b.callback_data for row in kw_kb.inline_keyboard for b in row if b.callback_data]
    assert "flt:kw:include:0" in kw_data
    assert "flt:kw:include:2" in kw_data
    assert "flt:include_deltext" in kw_data
    assert "flt:kwclear:include" in kw_data

    assert presets_keyboard().inline_keyboard
    assert source_detail_keyboard("kwork", True, 60, can_delete=False).inline_keyboard
    assert top_jobs_keyboard([1, 2, 3]).inline_keyboard
    prop_kb = proposal_keyboard(1, llm_enabled=False, url="https://kwork.ru/projects/1/view")
    assert prop_kb is not None and any(b.url == "https://kwork.ru/projects/1/view" for row in prop_kb.inline_keyboard for b in row)


async def test_alert_source_problem_escapes_html(config_manager, repo, converter) -> None:
    repository, _db = repo
    alerts: list[str] = []

    class AlertCapture:
        async def send_health_alert(self, text: str) -> None:
            alerts.append(text)

    from tests.test_engine_flow import FakeAdapter

    engine = Engine(config_manager, repository, converter, notifier=AlertCapture())
    adapter = FakeAdapter("kwork", [])
    await engine._alert_source_problem(adapter, "blocked", "<html><title>403 & Denied</title></html>", 300)
    assert len(alerts) == 1
    assert "<html>" not in alerts[0]
    assert "&lt;html&gt;" in alerts[0]
    assert "403 &amp; Denied" in alerts[0]


async def test_safe_edit_ignores_not_modified_without_spam() -> None:
    from aiogram.exceptions import TelegramBadRequest
    from app.telegram.handlers import safe_edit

    msg = MagicMock(spec=Message)
    msg.edit_text = AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: message is not modified"))
    msg.answer = AsyncMock()
    cb = MagicMock()
    cb.message = msg

    await safe_edit(cb, "same text")
    msg.answer.assert_not_called()


async def test_cold_start_hides_filtered_noise_from_top_and_stats(config_manager, repo, converter, make_job) -> None:
    repository, _db = repo
    from tests.test_engine_flow import FakeAdapter, attach

    engine = Engine(config_manager, repository, converter)
    good = make_job(source="kwork", external_id="good1", title="Создать Telegram-бота на Python", description="Нужен бот для магазина", budget_rub=5000, proposals_count=1)
    bad = make_job(source="kwork", external_id="bad1", title="Казино ставки 18+", description="Нужно казино и ставки", budget_rub=50000, proposals_count=0)
    attach(engine, FakeAdapter("kwork", [good, bad]))
    await engine.initialize()
    await engine.scan_once(names=["kwork"])

    top = await repository.recent_top_jobs(limit=10, hours=24)
    assert [row.external_id for row in top] == ["good1"]
    stats = await repository.stats(24)
    assert [item["title"] for item in stats["top"]] == ["Создать Telegram-бота на Python"]


async def test_live_updates_refreshes_card_with_updated_proposals(config_manager, repo, converter, make_job) -> None:
    repository, database = repo
    refreshed_seen: list[tuple[int | None, str | None]] = []

    class TrackingNotifier:
        async def refresh_card(self, notification, row, *, stale_reason=None, cross_posts=None) -> None:
            refreshed_seen.append((row.proposals_count, stale_reason))

        async def mark_stale(self, notification, row, reason, *, cross_posts=None) -> None:
            refreshed_seen.append((row.proposals_count, reason))

    from tests.test_engine_flow import FakeAdapter, attach

    class LiveFakeAdapter(FakeAdapter):
        def __init__(self, name: str, next_proposals: int) -> None:
            super().__init__(name, [])
            self.next_proposals = next_proposals

        def needs_details(self, job) -> bool:
            return True

        async def fetch_details(self, job):
            copy = job.model_copy(deep=True)
            copy.proposals_count = self.next_proposals
            copy.status = "open"
            return copy

    engine = Engine(config_manager, repository, converter, notifier=TrackingNotifier())
    adapter = LiveFakeAdapter("kwork", next_proposals=3)
    attach(engine, adapter)

    job = make_job(source="kwork", external_id="live1", proposals_count=0, status="open")
    row, _ = await repository.upsert_job(job, ScoringResult(base_score=75, total_score=75, components=ScoreComponents()))
    notif = await repository.mark_notified(row.id, chat_id=1, message_id=50, score=75)
    async with database.session() as session:
        n = await session.get(Notification, notif.id)
        n.sent_at = utcnow() - timedelta(minutes=5)
        await session.commit()

    await engine.live_updates_once()
    assert refreshed_seen == [(3, None)]

    # Next stage: jumps to 15 proposals -> must mark stale WITH updated proposals_count=15 (not old 3!)
    adapter.next_proposals = 15
    async with database.session() as session:
        n = await session.get(Notification, notif.id)
        n.sent_at = utcnow() - timedelta(minutes=15)
        await session.commit()

    await engine.live_updates_once()
    assert len(refreshed_seen) == 2
    assert refreshed_seen[1][0] == 15
    assert "15" in (refreshed_seen[1][1] or "")


def test_deduplicator_compares_budgets_in_same_currency_or_rub(make_job) -> None:
    from app.core.deduplicator import Deduplicator

    dedup = Deduplicator()
    usd_job = make_job(
        source="weblancer",
        external_id="w1",
        title="Сделать Telegram бота для клиники",
        description="Нужен простой бот записи",
        currency="USD",
        budget_min=100,
        budget_max=100,
        budget_rub=9200,
        budget_usd=100,
    )
    rub_same_real = make_job(
        source="kwork",
        external_id="k1",
        title="Сделать Telegram бота для клиники",
        description="Нужен простой бот онлайн записи клиентов",
        currency="RUB",
        budget_min=9000,
        budget_max=9000,
        budget_rub=9000,
    )
    rub_tiny = make_job(
        source="fl_ru",
        external_id="f1",
        title="Сделать Telegram бота для клиники",
        description="Нужен простой бот онлайн записи клиентов",
        currency="RUB",
        budget_min=100,
        budget_max=100,
        budget_rub=100,
    )
    # $100 (~9200 RUB) matches 9000 RUB better than 100 RUB
    assert dedup.similarity(usd_job, rub_same_real) > dedup.similarity(usd_job, rub_tiny)


def test_generic_html_needs_details_and_self_attr_list(make_config, stub_factory, converter, make_job) -> None:
    from bs4 import BeautifulSoup
    from app.sources.generic_html import GenericHTMLAdapter

    cfg = make_config(
        kind="html",
        params={"url": "https://board.test/list", "fetch_details": True},
        selectors={
            "item": "div.card",
            "title": "a.title",
            "skills": ":self@data-tags",
            "detail": {"description": "#full"},
        },
    )
    adapter = GenericHTMLAdapter(cfg, stub_factory({}), converter)
    job = make_job(description="короткий анонс", url="https://board.test/1")
    assert adapter.needs_details(job) is True

    soup = BeautifulSoup('<div class="card" data-tags="python"><a class="title" href="/1">Заказ</a></div>', "lxml")
    parsed = adapter.parse_node(soup.select_one("div.card"), "https://board.test")
    assert parsed is not None
    assert parsed.skills == ["python"]


def test_freelance_ru_parses_moscow_time_and_no_fake_budget_from_card(make_config, stub_factory, converter) -> None:
    from bs4 import BeautifulSoup
    from app.sources.native.freelance_ru import FreelanceRuAdapter

    adapter = FreelanceRuAdapter(make_config(name="freelance_ru", kind="freelance_ru"), stub_factory({}), converter)
    html_card = """
    <article class="task-card">
      <a class="task-card__title-link" href="/task/view/999">Создание 500 карточек на сайте</a>
      <p class="task-card__desc">Нужно загрузить 500 позиций без указания цены</p>
      <div class="task-card__budget">Договорная</div>
      <div class="task-card__foot-item" title="24.11.2026 15:00">сегодня</div>
    </article>
    """
    card = BeautifulSoup(html_card, "lxml").select_one("article.task-card")
    job = adapter.parse_card(card, "https://freelance.ru/projects/")
    assert job is not None
    assert job.budget_min is None
    assert job.budget_type == "negotiable"
    assert job.published_at is not None
    assert job.published_at.hour == 12  # 15:00 MSK == 12:00 UTC



