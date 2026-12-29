"""Exercise real MCP tools without contacting a model provider."""

from dataclasses import replace
from unittest.mock import AsyncMock, patch

from starlette.testclient import TestClient

from mes_agent.agent import BAT_TOOLS, MES_TOOLS, MesAgent
from mes_agent.app import create_app
from mes_agent.config import load
from mes_ontology import store


def test_chat_source_scope(tmp_path):
    cfg = replace(load({"AGENT_API_KEY": "offline"}), traces_dir=tmp_path)
    with patch.object(MesAgent, "_pick_working_api_key", AsyncMock(return_value="offline")), \
         TestClient(create_app(cfg)) as client:
        for source, expected in [("mes", MES_TOOLS), ("bat2024", BAT_TOOLS)]:
            tools = client.get("/api/tools", params={"source": source}).json()["tools"]
            assert {t["name"] for t in tools} == expected
        assert not BAT_TOOLS & MES_TOOLS
        bad = client.post("/api/chat", json={"source": "auto", "question": "查询"})
        assert "数据源只能" in bad.text

        seen = []

        def inspect_run(agent, question):
            assert not agent.mcp_servers
            seen.append({t.name for t in agent.tools})
            raise RuntimeError("offline test")

        with patch("mes_agent.agent.Runner.run_streamed", side_effect=inspect_run):
            for source in ["bat2024", "mes", None]:
                payload = {"question": "查询另一套库"}
                if source:
                    payload["source"] = source
                client.post("/api/chat", json=payload)
        assert seen == [BAT_TOOLS, MES_TOOLS, MES_TOOLS]

        # The second database is optional in the minimal CI installation.
        if store.run_query("SELECT to_regclass('public.triples')", source="bat2024").rows[0][0]:
            response = client.post("/api/chat", json={
                "source": "bat2024", "question": "武汉1工厂正极1号线昨天生产了多少电芯？",
            })
            assert "WH-P1-E101" in response.text and "无法统计" in response.text, response.text
            assert "华东一号基地" not in response.text
