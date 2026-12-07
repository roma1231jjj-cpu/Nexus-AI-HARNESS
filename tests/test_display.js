/* Тесты нормализации «месива» для отображения: node tests/test_display.js */
const fs = require("fs");
const path = require("path");
const assert = require("assert");

const here = path.dirname(__filename);
(0, eval)(fs.readFileSync(path.join(here, "..", "nexus", "ui", "display.js"), "utf8"));

const N = nexusNormalizeDisplay;
const NL = "\n";
let failed = 0;
function check(name, got, want) {
  try { assert.strictEqual(got, want); console.log("ok  " + name); }
  catch (e) { failed++; console.log("FAIL " + name + NL + "  got:  " + JSON.stringify(got) + NL + "  want: " + JSON.stringify(want)); }
}

// сырые \n / \t / \" / \\ раскрываются
check("raw \\n", N("Строка один\\nСтрока два"), "Строка один" + NL + "Строка два");
check("raw \\t", N("a\\tb"), "a\tb");
check("raw quote", N('Он сказал \\"привет\\"'), 'Он сказал "привет"');
check("raw backslash", N("Путь C:\\\\dir\\\\file"), "Путь C:\\dir\\file");
check("raw \\r\\n", N("a\\r\\nb"), "a" + NL + "b");
check("unicode", N("\\u041f\\u0440\\u0438\\u0432\\u0435\\u0442"), "Привет");
check("surrogate pair", N("\\ud83d\\ude00"), "\ud83d\ude00");

// двойное экранирование: до 2 проходов
check("double \\n", N("a\\\\nb"), "a" + NL + "b");
check("double unicode", N("\\\\u0041"), "A");
check("triple stays one level", N("a\\\\\\\\nb"), "a\\nb");

// чистый текст не искажается
check("plain text untouched", N("Просто текст, без тайн."), "Просто текст, без тайн.");
check("markdown stars kept", N("- пункт один\\n- пункт два"), "- пункт один" + NL + "- пункт два");
check("\\* not unescaped", N("жирный \\*не жирный\\*"), "жирный \\*не жирный\\*");

// код не трогаем: ```-блок целиком и inline `...`
const codeBlock = "Текст до\\n```python\\nprint(\"a\\\\n\")\\nx = 1\\n```\\nТекст после";
check("code block untouched", N(codeBlock),
  "Текст до" + NL + "```python\\nprint(\"a\\\\n\")\\nx = 1\\n```" + NL + "Текст после");
check("inline code untouched", N("используй `C:\\new` тут\\nДальше"),
  "используй `C:\\new` тут" + NL + "Дальше");
check("inline stays literal", N("значение `\\n` в коде"), "значение `\\n` в коде");

// JSON-обрывок: извлекаем text
check("json extracted", N('{"text": "Привет\\nМир"}'), "Привет" + NL + "Мир");
check("json with unicode", N('{"text": "\\u041e\\u043a"}'), "Ок");
check("json double-escaped", N('{"text": "строка\\\\nстрока"}'), "строка" + NL + "строка");
check("json with other scalar fields", N('{"role": "assistant", "text": "Готово"}'), "Готово");
check("json inside prose not extracted", N('Ответ: {"text": "x"} конец'), 'Ответ: {"text": "x"} конец');
check("json without text field kept", N('{"result": 42}'), '{"result": 42}');
check("nested json object kept", N('{"text": "a", "meta": {"b": 1}}'), '{"text": "a", "meta": {"b": 1}}');

// смесь: валидный JSON, внутри markdown и код
const mix = '{"text": "План:\\\\n1. Шаг\\\\n```js\\\\nvar a = 1;\\\\n```"}';
check("json with code inside", N(mix),
  "План:" + NL + "1. Шаг" + NL + "```js\\nvar a = 1;\\n```");

// пути: \u без 4 hex и одиночный \r остаются
check("path \\users kept", N("C:\\users\\roma1"), "C:\\users\\roma1");
check("path \\n still unwrapped (spec)", N("Файл в C:\\nexus"), "Файл в C:" + NL + "exus");

// часть JSON в стриме: escape раскрывается, извлечение подождёт полного текста
check("partial json unescaped", N('{"text": "Привет\\nМи'), '{"text": "Привет' + NL + "Ми");

// M3: строка-выглядящая-как-код с \\n внутри кавычек остаётся литералом
check("code string literal kept", N('print("x\\ny")'), 'print("x\\ny")');
check("code string console kept", N('console.log("done\\nnext")'), 'console.log("done\\nnext")');
check("code string path kept", N('path = "C:\\temp\\next"'), 'path = "C:\\temp\\next"');
check("code string after prose", N('Ответ готов\\nprint("a\\nb")'),
  "Ответ готов" + NL + 'print("a\\nb")');
check("code string double escape kept", N('print("a\\\\nb")'), 'print("a\\\\nb")');
// обычный текст и заэкранированные кавычки без \\n внутри — как раньше
check("prose quotes still unwrapped", N('Он сказал \\"привет\\" и уехал\\nдомой'),
  'Он сказал "привет" и уехал' + NL + "домой");
// JSON-строка (валидная и обрывок) по-прежнему раскрывается целиком
check("json line still unwrapped", N('{"text": "a\\nb"}'), "a" + NL + "b");
check("partial json with braces still unwrapped", N('{"text": "a\\nb"'), '{"text": "a' + NL + 'b"');

// чистый текст стабилен при повторной нормализации
check("clean text stable", N(N("Обычный ответ")), "Обычный ответ");

// md() интеграция: esc + md из app.js поверх display.js
const appSrc = fs.readFileSync(path.join(here, "..", "nexus", "ui", "app.js"), "utf8");
const escFn = appSrc.slice(appSrc.indexOf("const esc ="), appSrc.indexOf("function md(text)"));
const mdFn = appSrc.slice(appSrc.indexOf("function md(text)"), appSrc.indexOf("const shortJson"));
(0, eval)(escFn + mdFn);
const html = md("Заголовок\\n**жирный** и `код`\\n```\\nraw \\\\n inside\\n```");
check("md renders bold", html.includes("<b>жирный</b>"), true);
check("md renders code span", html.includes("<code>код</code>"), true);
check("md code block keeps escapes", html.includes("raw \\\\n inside"), true);
check("md no raw \\n outside code", !/<p>[^<]*\\n[^<]*<\/p>/.test(html.replace(/<pre>[\s\S]*?<\/pre>/g, "")), true);
const mdJson = md('{"text": "Ответ\\nготов"}');
check("md json extracted", mdJson.includes("Ответ") && mdJson.includes("готов") && !mdJson.includes('\\"text'), true);
const mdMix = md('{"text": "План:\\\\n1. Шаг\\\\n```js\\\\nvar a = 1;\\\\n```"}');
check("md json with code", mdMix.includes("<pre><code>") && mdMix.includes("1. Шаг"), true);
const mdStars = md("- пункт\\n- второй");
check("md list markers kept", mdStars.includes("- пункт") && mdStars.includes("- второй"), true);

console.log(failed ? NL + failed + " FAILED" : NL + "ALL DISPLAY TESTS OK");
process.exit(failed ? 1 : 0);
