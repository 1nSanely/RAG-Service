"use strict";

window.addEventListener("DOMContentLoaded", async () => {
  let legacyAccess = false;
  try {
    const response = await fetch("/health", { cache: "no-store" });
    if (response.ok) legacyAccess = !(await response.json()).accounts_enabled;
  } catch { /* The schema can still be read without service status. */ }
  window.ui = SwaggerUIBundle({
    url: "/openapi.json",
    dom_id: "#swagger-ui",
    deepLinking: true,
    docExpansion: "list",
    defaultModelsExpandDepth: -1,
    displayRequestDuration: true,
    filter: true,
    persistAuthorization: false,
    presets: [SwaggerUIBundle.presets.apis],
    layout: "BaseLayout",
    requestInterceptor(request) {
      if (!legacyAccess) return request;
      let key = "";
      try {
        key = sessionStorage.getItem("rag-access-key") || "";
      } catch { /* Public API reference remains available with restricted storage. */ }
      if (key && new URL(request.url, location.origin).origin === location.origin) {
        request.headers["X-API-Key"] = key;
      }
      return request;
    },
  });
});
