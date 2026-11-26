"""Пакет G: v2 — единственный фронт приложения.

С 26.11.2026 старый фронт (legacy) удалён по решению владельца: на "/" и
"/admin" отдаётся v2, отдельных маршрутов /legacy и /legacy/admin больше
нет, режима CRM_FRONTEND не существует. Эти тесты фиксируют новый контракт:
корень и /admin всегда ведут в v2, а удалённых маршрутов на сервере нет.

ВАЖНО: main импортируется внутри тестов, а не на уровне модуля — импорт
main создаёт таблицы (create_all на импорте), и на этапе коллекции он
сработал бы ДО session-фикстуры с продовым DDL, уронив её на
«table users already exists» (см. conftest).
"""


def test_root_redirects_to_v2(client):
    """Корень всегда отдаёт v2: другого фронта у приложения больше нет."""
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302, r.text
    assert r.headers["location"] == "/v2/"


def test_admin_follows_to_v2(client):
    """Админка — раздел «Пульт» внутри SPA v2, отдельной страницы нет."""
    r = client.get("/admin", follow_redirects=False)
    assert r.status_code == 302, r.text
    assert r.headers["location"] == "/v2/"


def test_legacy_routes_are_gone(client):
    """Удалённый легаси не должен отвечать даже 404-заглушкой с файлом."""
    for path in ("/legacy", "/legacy/admin"):
        assert client.get(path).status_code == 404, path


def test_legacy_assets_are_not_served(client):
    """Каталоги легаси (/css, /js) больше не смонтированы."""
    for path in ("/css/style.css", "/js/features.js"):
        assert client.get(path).status_code == 404, path


def test_manifest_and_static_are_gone(client):
    """Манифест и /static/logo.svg были частью легаси — v2 их не использует."""
    for path in ("/manifest.json", "/static/logo.svg"):
        assert client.get(path).status_code == 404, path


def test_v2_is_the_only_frontend(client):
    """Статика v2 на месте и отдаётся как раньше."""
    r = client.get("/v2/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
