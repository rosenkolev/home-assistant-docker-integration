// Starts the panel tests: node tests/panel/serve.mjs, then open http://localhost:18999
//
//   panel.test.mjs           the tests
//   runner.mjs               opens the panel for a test, and clicks and types as a user
//   fake-home-assistant.mjs  the Home Assistant the panel talks to, with made-up data
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PORT = 18999;
const TESTS = path.dirname(fileURLToPath(import.meta.url));
const PANEL = path.join(TESTS, "../../custom_components/docker_apps/www");

const page = (script) => `<!doctype html><meta charset="utf-8"><script type="module" src="${script}"></script>`;
const PAGES = {
  "/": page("/panel.test.mjs"), // the tests and their results
  "/panel": page("/fake-home-assistant.mjs"), // the panel: each test opens it anew, in a frame
};

http
  .createServer((request, response) => {
    const { pathname } = new URL(request.url, "http://localhost");
    const file = path.join(pathname.startsWith("/www/") ? PANEL : TESTS, path.basename(pathname));
    const send = (type, body) => {
      response.writeHead(200, { "Content-Type": `${type}; charset=utf-8`, "Cache-Control": "no-store" });
      response.end(body);
    };
    if (PAGES[pathname]) send("text/html", PAGES[pathname]);
    else if (/\.m?js$/.test(file) && fs.existsSync(file)) send("text/javascript", fs.readFileSync(file));
    else response.writeHead(404).end();
  })
  .listen(PORT, "127.0.0.1", () => console.log(`Panel tests: open http://localhost:${PORT}`));
