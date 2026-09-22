import importlib.util
from functools import cache
from pathlib import Path

APP_PATH = Path(__file__).resolve().parents[1] / "services" / "checkout-service" / "app.py"


@cache
def _load_checkout():
    spec = importlib.util.spec_from_file_location("checkout_service_app", APP_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_metrics_can_be_silenced_without_stopping_the_service(monkeypatch):
    module = _load_checkout()
    original = dict(module.config)
    try:
        updated = module.set_config(module.ConfigUpdate(metrics_enabled=False))

        assert updated["metrics_enabled"] is False
        assert module.metrics().status_code == 503
        assert module.health()["status"] == "ok"
    finally:
        module.config.clear()
        module.config.update(original)


def test_metrics_switch_restores_the_healthy_scrape_contract():
    module = _load_checkout()
    original = dict(module.config)
    try:
        module.set_config(module.ConfigUpdate(metrics_enabled=False))
        updated = module.set_config(module.ConfigUpdate(metrics_enabled=True))
        response = module.metrics()

        assert updated["metrics_enabled"] is True
        assert response.status_code == 200
        assert response.media_type == module.CONTENT_TYPE_LATEST
    finally:
        module.config.clear()
        module.config.update(original)
