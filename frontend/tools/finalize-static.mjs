import { mkdir, readFile, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";

const output = fileURLToPath(new URL("../dist-static/", import.meta.url));
const html = await readFile(resolve(output, "index.html"), "utf8");
const metadata = JSON.parse(await readFile(resolve(output, "static-api-config.json"), "utf8"));
const preview = metadata.deploymentMode === "preview";
const accountRoutes = ["sign-in", "sign-up", "extract", "templates", "account", "usage"];
for (const route of ["studio", "documents", "legacy", "privacy", "knowledge", ...(!preview ? accountRoutes : [])]) {
  await mkdir(resolve(output, route), { recursive: true });
  await writeFile(resolve(output, route, "index.html"), html);
}
const redirectedRoutes = ["parse", ...(preview ? accountRoutes : [])];
for (const route of redirectedRoutes) {
  await mkdir(resolve(output, route), { recursive: true });
  await writeFile(resolve(output, route, "index.html"), '<!doctype html><html lang="en"><head><meta charset="UTF-8"><meta http-equiv="refresh" content="0;url=/studio"><title>Open Document Studio — TaffyBop</title></head><body><a href="/studio">Open Document Studio</a></body></html>\n');
}
await writeFile(resolve(output, "404.html"), html);
await writeFile(resolve(output, "_redirects"), `${redirectedRoutes.map((route) => `/${route} /studio 301\n`).join("")}/* /index.html 200\n`);
await writeFile(resolve(output, "robots.txt"), "User-agent: *\nAllow: /\n");
console.log("UI routes ready: /, /sign-in, /sign-up, /documents, /studio, /legacy, /knowledge, /privacy, /parse, /extract, /templates, /account, /usage. Serve alongside the Python API (/v2; /v1/llamaparse compatibility).");
