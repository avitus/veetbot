// A mistyped or retired address must land on the site's own page, with a way
// back, instead of the framework's bare default. The static export writes the
// not-found route to 404.html, which Nginx serves for a missing file.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const notFound = () => readFile(new URL("../out/404.html", import.meta.url), "utf8");

function attributeValues(html, name) {
  return [...html.matchAll(new RegExp(`\\s${name}="([^"]*)"`, "g"))].map((match) => match[1]);
}

test("the not-found page is the site's own, says what happened and is kept out of search", async () => {
  const html = await notFound();
  assert.match(html, /<html lang="en"/);
  assert.match(html, /<title>Page not found \| Veetbot<\/title>/);
  assert.match(html, /<h1[^>]*>[^<]*(?:not found|doesn(?:’|&#x27;|')t exist)[^<]*<\/h1>/i);
  assert.match(html, /<meta name="robots" content="noindex"\/>/);
  assert.doesNotMatch(html, /<link rel="canonical"/, "a missing page has no canonical address");
  assert.doesNotMatch(html, /This page could not be found/, "the framework's default page must not ship");
});

test("the not-found page keeps the site's navigation and offers a way home", async () => {
  const html = await notFound();
  assert.match(html, /<header class="site-header shell">/);
  const body = html.match(/<\/header>([\s\S]*?)<footer/)?.[1] ?? "";
  assert.match(body, /<a[^>]*href="\/"[^>]*>/, "the page body must link to the homepage");
  const footer = html.match(/<footer[\s\S]*?<\/footer>/)?.[0] ?? "";
  for (const target of ["/privacy", "/tos"]) {
    assert.ok(footer.includes(`href="${target}"`), `the footer omits ${target}`);
  }
});

test("the not-found page loads only the site's own code and collects nothing", async () => {
  const html = await notFound();
  const loaded = [
    ...attributeValues(html, "src"),
    ...[...html.matchAll(/<link rel="(?:stylesheet|preload|icon|shortcut icon|modulepreload)"[^>]*\shref="([^"]*)"/g)]
      .map((match) => match[1]),
  ];
  assert.ok(loaded.length > 0);
  for (const resource of loaded) {
    assert.ok(resource.startsWith("/") && !resource.startsWith("//"), `the page loads ${resource} from elsewhere`);
  }
  assert.doesNotMatch(html, /<form\b|<input\b|<iframe\b|<textarea\b/i);
});
