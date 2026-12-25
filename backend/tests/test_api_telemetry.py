"""The local-first API must not activate ambient framework telemetry."""
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import _logs, metrics, trace


def test_api_disables_native_telemetry_even_with_ambient_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    monkeypatch.setenv("HYDRALAB_APP_DATA_ROOT", str(tmp_path / "app-data"))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HYDRALAB_PROJECT_ROOT", str(project))
    monkeypatch.delenv("HYDRALAB_RUNTIME_MANAGED", raising=False)
    monkeypatch.setenv("HYDRALAB_SECRET_STORE", "memory")
    monkeypatch.setenv("FASTAPI_OTEL_AUTO_CONFIGURE", "true")
    # Importing hydra.app constructs the module-level application and writes
    # its runtime descriptor. The first import must use the test roots too.
    from hydra import app as hydra_app

    captured = []

    def create_framework(**kwargs):
        captured.append(kwargs.get("telemetry"))
        return FastAPI(**kwargs)

    def unexpected_provider():
        raise AssertionError("Local API consulted an ambient telemetry provider")

    monkeypatch.setattr(hydra_app, "FastAPI", create_framework)
    monkeypatch.setattr(trace, "get_tracer_provider", unexpected_provider)
    monkeypatch.setattr(metrics, "get_meter_provider", unexpected_provider)
    monkeypatch.setattr(_logs, "get_logger_provider", unexpected_provider)

    app = hydra_app.create_app()
    assert captured == [{
        "tracing": False, "metrics": False, "logs": False,
        "operation_spans": False, "auto_configure": False,
    }]
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
