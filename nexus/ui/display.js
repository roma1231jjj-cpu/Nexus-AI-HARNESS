/* Нормализация текста модели для ОТОБРАЖЕНИЯ: раскрытие escape-последовательностей
   (\n, \t, \r\n, \", \\, \uXXXX, \/) и извлечение текста из сырого JSON {"text": "..."}.
   Сам текст ответа не меняется — правится только то, что попадает в разметку.
   Код не трогаем: ```-блоки целиком и inline-код `...` остаются как есть.
   Одиночный \r не раскрываем (пути вида C:\roma1), только пара \r\n.
   M3: литерал \n внутри строк-выглядящих-как-код (print("x\ny")) остаётся
   литералом — строка в кавычках, содержащая \n/\t, не разворачивается.
   JSON-обрывки стрима (строка начинается с {) — исключение: там это данные. */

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

function nexusUnescapeLine(line) {
  // Строка начинается с { — JSON-обрывок стрима (ключ в кавычках, ещё не валидный):
  // тут escape — данные модели, раскрываем как раньше.
  if (/^\s*\{/.test(line)) return nexusUnescapeDeep(line, 2).replace(/\r\n?/g, "\n");
  // Ищем строковые литералы в кавычках, внутри которых есть \n или \t:
  // это код (print("x\ny"), путь в строке) — содержимое не разворачиваем.
  const ranges = [];
  let i = 0;
  while (i < line.length) {
    const ch = line[i];
    if (ch === "\\") { i += 2; continue; }
    if (ch === "\"" || ch === "'") {
      let j = i + 1;
      while (j < line.length) {
        if (line[j] === "\\") { j += 2; continue; }
        if (line[j] === ch) break;
        j += 1;
      }
      if (j < line.length && /\\[nt]/.test(line.slice(i + 1, j))) {
        ranges.push([i, j + 1]);
        i = j + 1;
        continue;
      }
      i = j < line.length ? j + 1 : line.length;
      continue;
    }
    i += 1;
  }
  if (!ranges.length) return nexusUnescapeDeep(line, 2).replace(/\r\n?/g, "\n");
  let out = "";
  let pos = 0;
  for (const [a, b] of ranges) {
    out += nexusUnescapeDeep(line.slice(pos, a), 2).replace(/\r\n?/g, "\n") + line.slice(a, b);
    pos = b;
  }
  out += nexusUnescapeDeep(line.slice(pos), 2).replace(/\r\n?/g, "\n");
  return out;
}

function nexusUnescapeLines(text) {
  // Разбивка по реальным \n: литерал \n остаётся внутри одной строки и
  // защищается вместе с кавычками, а не разрывает строку на куски.
  return String(text).split("\n").map(nexusUnescapeLine).join("\n");
}

function nexusNormalizePlain(seg) {
  const source0 = String(seg);
  const jsonText = nexusJsonText(source0);
  const source = jsonText == null ? source0 : jsonText;
  return source.split("```").map((chunk, i) => {
    if (i % 2 === 1) return chunk;
    return chunk.split(NEXUS_INLINE_RE).map((part, j) =>
      j % 2 === 1 ? part : nexusUnescapeLines(part)
    ).join("");
  }).join("```");
}

function nexusNormalizeDisplay(text) {
  return nexusNormalizePlain(text);
}
