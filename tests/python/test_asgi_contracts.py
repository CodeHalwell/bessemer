"""Replay the native client contracts through an independent ASGI transport."""

from test_fastapi_reference import reference_installed

if reference_installed:
    import test_client_options
    import test_docs_options
    import test_fastapi_reference
    import test_frontend_parity
    import test_generator_routes
    import test_parameter_parity
    import test_registration_parity
    import test_route_limits
    import test_transport_parity
    import test_validation_options
    import test_websocket_asgi_parity
    import test_ws_parity
    from starlette.testclient import TestClient, WebSocketDenialResponse
    from starlette.websockets import WebSocketDisconnect

    class HostedRoutes(test_fastapi_reference.BessemerContract):
        client = TestClient

    class HostedClient(test_client_options.ClientContract):
        client = TestClient

    class HostedDocs(test_docs_options.DocsContract):
        client = TestClient

    class HostedFrontend(test_frontend_parity.FrontendContract):
        client = TestClient

    class HostedGenerators(test_generator_routes.GeneratorContract):
        client = TestClient

    class HostedParameters(test_parameter_parity.ParameterModelTests):
        client = TestClient

    class HostedRegistration(test_registration_parity.Registration):
        client = TestClient

    class HostedLimits(test_route_limits.RequestLimits):
        client = TestClient

    class HostedTransport(test_transport_parity.Transport):
        client = TestClient

    class HostedValidation(test_validation_options.ValidationOptionsTests):
        client = TestClient

    class HostedSockets(test_ws_parity.WebSocketInputTests):
        client = TestClient
        disconnect = WebSocketDisconnect

    class HostedDenials(test_websocket_asgi_parity.WebSocketDenialTests):
        client = TestClient
        denial = WebSocketDenialResponse
