import json
from pathlib import Path

from app.main import app

FIXTURE = Path(__file__).parent / "fixtures" / "ai_connections_openapi.json"


def connection_contract() -> dict:
    schema = app.openapi()
    paths = {key: value for key, value in schema["paths"].items() if key.startswith("/api/v1/settings/ai/")}
    names: set[str] = set()
    pending = [paths]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            reference = item.get("$ref", "")
            if reference.startswith("#/components/schemas/"):
                name = reference.rsplit("/", 1)[1]
                if name not in names:
                    names.add(name)
                    pending.append(schema["components"]["schemas"][name])
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return {"paths": paths, "schemas": {key: schema["components"]["schemas"][key] for key in sorted(names)}}


def test_connection_openapi_contract_has_no_accidental_drift() -> None:
    assert connection_contract() == json.loads(FIXTURE.read_text())


def test_connection_public_response_has_no_secret_fields_and_write_is_documented() -> None:
    contract = connection_contract()
    request = contract["schemas"]["ProviderConnectionPut"]
    assert request["properties"]["api_key"]["writeOnly"] is True
    assert "Omitted preserves" in request["properties"]["compatible_tools_enabled"]["description"]
    assert request["properties"]["model_id"].get("default") is None
    response = contract["schemas"]["ProviderConnectionView"]
    assert "model_id" in response["required"]
    assert "compatible_tools_enabled" in response["required"]
    assert any(schema.get("type") == "null" for schema in response["properties"]["model_id"].get("anyOf", []))
    assert not {"api_key", "encrypted_api_key", "user_id"} & set(response["properties"])
    assert all("Credential" not in key for key in contract["schemas"])
    operations = [operation for path in contract["paths"].values() for operation in path.values()]
    assert all(item["security"] == [{"CaloGraphSession": []}] for item in operations)
    ids = {item["operationId"] for item in operations}
    assert ids == {
        "ai_list_connections", "ai_get_connection", "ai_put_connection", "ai_delete_connection",
        "ai_get_provider_catalog", "ai_get_latest_connection_check", "ai_put_connection_check",
        "ai_get_settings", "ai_put_settings",
        "ai_get_routing", "ai_put_routing",
        "ai_list_consents", "ai_get_consent", "ai_put_consent", "ai_revoke_consent",
        "ai_get_subscription_status", "ai_disconnect_subscription",
        "ai_put_subscription_configuration",
        "ai_get_current_subscription_authorization", "ai_get_subscription_authorization",
        "ai_put_subscription_authorization", "ai_poll_subscription_authorization",
        "ai_cancel_subscription_authorization",
    }
    mutation = contract["paths"]["/api/v1/settings/ai/connections/{connection_id}"]["put"]
    assert "Idempotently" in mutation["description"]
    assert "201" in mutation["responses"]


def test_routing_contract_is_owner_scoped_and_cas_versioned() -> None:
    contract = connection_contract()
    request = contract["schemas"]["AIRoutingPut"]
    assert {"expected_configuration_version", "entries"} == set(request["properties"])
    entry = contract["schemas"]["AIRoutingEntryPut"]
    assert {"connection_id", "enabled"} == set(entry["properties"])
    response = contract["schemas"]["AIRoutingView"]
    assert {"configuration_version", "entries", "primary_connection_id"} <= set(response["properties"])
    assert all("user_id" not in schema.get("properties", {}) for schema in contract["schemas"].values())
    operations = contract["paths"]["/api/v1/settings/ai/routing"]
    assert set(operations) == {"get", "put"}
    assert all(operation["security"] == [{"CaloGraphSession": []}] for operation in operations.values())
    assert "CSRF" in operations["put"]["description"]


def test_data_consents_document_immutable_scope_and_explicit_history() -> None:
    contract = connection_contract()
    request = contract["schemas"]["AIConsentPut"]
    assert {"connection_id", "configuration_version", "purpose", "data_domains", "include_meal_names", "history", "policy_version"} <= set(request["required"])
    assert not {"user_id", "api_key", "base_url"} & set(request["properties"])
    history = contract["schemas"]["ConsentHistory"]
    assert {"mode", "start", "end"} <= set(history["required"])
    assert {"type": "null"} in history["properties"]["start"]["anyOf"]
    response = contract["schemas"]["AIConsentView"]
    assert not {"user_id", "api_key", "encrypted_api_key"} & set(response["properties"])
    assert "ConsentDataUse" not in contract["schemas"]
    path = contract["paths"]["/api/v1/settings/ai/consents/{consent_id}"]
    assert "201" in path["put"]["responses"]
    assert "204" in path["delete"]["responses"]
    assert all(code in path["put"]["responses"] for code in ("401", "403", "404", "409", "422"))
