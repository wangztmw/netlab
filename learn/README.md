# learn/ — 讲解用 HTML

这个文件夹专门放**给人看的知识讲解页**。和 `docs/` 的分工：

| | 给谁看 | 形态 | 什么时候读 |
|---|---|---|---|
| `docs/*.md` | 动手做实验的人 | 规格书：协议字段、验收标准、坑 | 做实验时对照 |
| `learn/*.html` | 想先弄懂的人 | 讲解：一条主线讲透，可交互 | 开工前 / 卡住时 |

## 现有页面

| 文件 | 讲什么 | 怎么打开 |
|---|---|---|
| `index.html` | **你按回车的那 0.1 秒** —— 用「一个包的一生」把 L1–L7 讲完。六节：一个包的一生 / 为什么分层 / 逐层讲 / 五个为什么 / 自测 / 下一步 | 双击，或 `make learn` |

## 约定（以后加新页面时照这个来）

1. **单文件、零依赖**：HTML + 内联 CSS + 内联 JS，不引外部字体/CDN/图表库。断网能看，`file://` 直开能跑。
2. **文件名用编号**：`02-tcp-状态机.html` 这样排，`index.html` 是入口（以后要做目录页就从它改）。
3. **一条主线**：每个页面只讲一条线，从头走到尾。不要做成"名词解释合集"。
4. **交互要能说明问题**：每个交互组件（按钮、滑块、动画）必须对应一个"光看文字不容易懂"的点，不要为了动而动。
5. **每节结尾留一句可验收的话**：例如「你现在应该能说出：为什么最小帧是 64 字节」。
6. **改完用 headless Chrome 看一眼**（可选，但推荐）：

   ```bash
   "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
     --headless --disable-gpu --virtual-time-budget=3000 \
     --window-size=1200,2600 --screenshot=/tmp/shot.png \
     "file://$PWD/index.html"
   ```

   或者 dump DOM 确认 JS 有没有真的跑起来：

   ```bash
   "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
     --headless --disable-gpu --virtual-time-budget=3000 \
     --dump-dom "file://$PWD/index.html" | grep -c 'id="frag-out"'
   ```
