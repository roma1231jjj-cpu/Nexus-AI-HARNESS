/* Нормализация текста модели для ОТОБРАЖЕНИЯ: раскрытие escape-последовательностей
   (\n, \t, \r\n, \", \\, \uXXXX, \/) и извлечение текста из сырого JSON {"text": "..."}.
   Сам текст ответа не меняется — правится только то, что попадает в разметку.
   Код не трогаем: ```-блоки целиком и inline-код `...` остаются как есть.
   Одиночный \r не раскрываем (пути вида C:\roma1), только пара \r\n. */

const NEXUS_UNESCAPE_RE = /\\(u[0-9a-fA-F]{4}|r\\n|n|t|"|\\|\/)/g;

function nexusUnescapeOnce(text) {
  return text.replace(NEXUS_UNESCAPE_RE, (m, seq) => {
    if (seq[0] === "u" || seq[0] === "U") {
      const code = parseInt(seq.slice(1), 16);
      return Number.isNaN(code) ? m : String.fromCharCode(code);
    }
    if (seq === "r\\n") return "\n";
    return { n: "\n", t: "\t", '"': '"', "\\": "\\", "/": "/" }[seq];
  });
}

function nexusUnescapeDeep(text, maxPasses) {
  let out = String(text);
  for (let i = 0; i < (maxPasses || 2); i++) {
    const next = nexusUnescapeOnce(out);
    if (next === out) break;
    out = next;
  }
  return out;
}

const NEXUS_INLINE_RE = /(`[^`\n]+`)/g;

function nexusJsonText(seg) {
  const s = String(seg).trim();
  if (s.length < 10 || s.charCodeAt(0) !== 0x7b || s.charCodeAt(s.length - 1) !== 0x7d) return null;
  try {
    const obj = JSON.parse(s);
    if (!obj || typeof obj !== "object" || Array.isArray(obj)) return null;
    if (typeof obj.text !== "string") return null;
    if (Object.keys(obj).some((k) => obj[k] != null && typeof obj[k] === "object")) return null;
    return obj.text;
  } catch { return null; }
}

function nexusNormalizePlain(seg) {
  const source0 = String(seg);
  const jsonText = nexusJsonText(source0);
  const source = jsonText == null ? source0 : jsonText;
  return source.split("```").map((chunk, i) => {
    if (i % 2 === 1) return chunk;
    return chunk.split(NEXUS_INLINE_RE).map((part, j) =>
      j % 2 === 1 ? part : nexusUnescapeDeep(part, 2).replace(/\r\n?/g, "\n")
    ).join("");
  }).join("```");
}

function nexusNormalizeDisplay(text) {
  return nexusNormalizePlain(text);
}
