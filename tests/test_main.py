"""Tests for the main application module."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from main import app, main
from utils.version import get_version


class TestMainApp:
    @pytest.fixture(autouse=True)
    def setup_client(self):
        self.client = TestClient(app)

    def test_app_metadata(self):
        assert app.title == "Medusa Backend API"
        assert app.version == get_version()
        assert app.docs_url == "/docs"
        assert app.redoc_url == "/redoc"

    def test_docs_endpoint(self):
        response = self.client.get("/docs")

        assert response.status_code == 200
        assert app.title in response.text

    def test_redoc_endpoint(self):
        response = self.client.get("/redoc")

        assert response.status_code == 200

    def test_openapi_schema(self):
        response = self.client.get("/openapi.json")

        assert response.status_code == 200

        info = response.json()["info"]

        assert info["title"] == app.title
        assert info["version"] == get_version()


class TestMainFunction:
    @patch("main.uvicorn.Server.serve")
    async def test_server_startup(self, mock_serve):
        await main()

        mock_serve.assert_awaited_once()

    @patch.dict("os.environ", {"PORT": "9000"})
    @patch("main.uvicorn.Server.serve")
    @patch("main.uvicorn.Config")
    async def test_custom_port(self, mock_config, mock_serve):
        await main()

        assert mock_config.call_args.kwargs["port"] == 9000
        mock_serve.assert_awaited_once()
