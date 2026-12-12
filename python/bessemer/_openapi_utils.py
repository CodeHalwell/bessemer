"""Generate an independent OpenAPI document for a set of route descriptions."""


def get_openapi(
    *,
    title: str,
    version: str,
    openapi_version: str = "3.1.0",
    summary: str | None = None,
    description: str | None = None,
    routes,
    webhooks=None,
    tags=None,
    servers=None,
    terms_of_service=None,
    contact=None,
    license_info=None,
    separate_input_output_schemas: bool = True,
    external_docs=None,
) -> dict:
    from .application import App, Router
    from .utils import generate_unique_id

    document = App(
        title=title,
        version=version,
        summary=summary,
        description=description,
        routes=routes,
        generate_unique_id_function=generate_unique_id,
        openapi_url=None,
        webhooks=Router(routes=webhooks),
        openapi_tags=tags,
        servers=servers,
        terms_of_service=terms_of_service,
        contact=contact,
        license_info=license_info,
        separate_input_output_schemas=separate_input_output_schemas,
        openapi_external_docs=external_docs,
    ).openapi()
    document["openapi"] = openapi_version
    return document
