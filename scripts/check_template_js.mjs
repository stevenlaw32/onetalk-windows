import fs from "node:fs";
import path from "node:path";

const root = path.resolve(import.meta.dirname, "..");
const templateDir = path.join(root, "src", "onetalk", "web", "templates");
const files = fs.readdirSync(templateDir).filter((name) => name.endsWith(".html"));
let checked = 0;

for (const file of files) {
  const html = fs.readFileSync(path.join(templateDir, file), "utf8");
  const scripts = html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/gi);
  let index = 0;
  for (const match of scripts) {
    index += 1;
    const source = match[1].trim();
    if (!source) continue;
    try {
      new Function(source);
    } catch (error) {
      throw new Error(`${file} inline script ${index}: ${error.message}`);
    }
    checked += 1;
  }
}

console.log(`Template JavaScript parsed: ${checked} inline scripts`);
