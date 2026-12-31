'use strict'

const one = selector => document.querySelector(selector)
const all = selector => [...document.querySelectorAll(selector)]
const repo = 'https://github.com/2123345397-star/social-reader'
const install = one('#install').textContent
const mcp = {command: 'uvx', args: ['--from', install.split('"')[1], 'social-reader-mcp']}
const config = {
  CLI: ['Terminal', install,
    'doctor 会在本地检查工具是否可用，不会向平台发送请求。',
    'Doctor checks your local setup without sending a request to any platform.'],
  Codex: ['~/.codex/config.toml',
    `[mcp_servers.social-reader]\ncommand = "${mcp.command}"\nargs = ${JSON.stringify(mcp.args)}`,
    '把这一节加入用户配置，保留其他服务。保存后重启 Codex。',
    'Add this section to your user configuration, keep your other servers and restart Codex.'],
  'Claude Code': ['Terminal',
    `claude mcp add --transport stdio --scope user social-reader -- ${mcp.command} ${mcp.args.join(' ')}`,
    '运行后在 Claude Code 中输入 /mcp 检查连接。',
    'Run the command, then enter /mcp in Claude Code to check the connection.'],
  Antigravity: ['mcp_config.json',
    JSON.stringify({mcpServers:{'social-reader':mcp}}, null, 2),
    '在 MCP 设置里打开原始配置，把 social-reader 合并到已有的 mcpServers 对象中。',
    'Open the raw MCP configuration and merge social-reader into your existing mcpServers object.']
}
const examples = {
  resolve: ['resolve_link', {url_or_text:'https://x.com/jack/status/20',include_images:true},
    'resolve "https://x.com/jack/status/20"',
    '先读正文和图片链接。需要看图时，用 MCP 请求图片数据，再检查实际返回的图片。',
    'Start with the post and its image links. To inspect photos, request image blocks via MCP and check what came back.'],
  transcript: ['get_transcript', {url_or_id:'https://youtu.be/jNQXAC9IVRw',include_segments:true},
    'transcript "https://youtu.be/jNQXAC9IVRw" --segments',
    '用带时间戳的字幕定位原话。没有公开字幕时，可以另行安装本地语音识别。',
    'Locate a quote with timed captions. If captions are missing, local speech recognition is an optional extra.'],
  keyframes: ['extract_keyframes', {url_or_local_path:'dawn.mp4',count:6,contact_sheet:true},
    'keyframes dawn.mp4 --count 6 --contact-sheet',
    '下载上面的短片，在文件所在目录运行命令。FFmpeg 会把六帧拼成一张 JPEG。',
    'Download the clip above and run the command in the same folder. FFmpeg combines six frames into a single JPEG.'],
  audio: ['extract_audio', {url_or_local_path:'clip.mp4',start_sec:0,end_sec:20},
    'audio clip.mp4 --start 0 --end 20',
    '换成自己的有声视频。提取前 20 秒音频，查看节奏估计和剪辑点与节拍的吻合程度。',
    'Use your own video with sound. Extract the first 20 seconds, estimate the tempo and compare cuts with beats.'],
  search: ['search_social_links', {platform:'x',query:'alpine sunrise',limit:3,resolve:true},
    'search x "alpine sunrise" --limit 3 --resolve',
    '在 X 或抖音上查找公开链接，逐条尝试读取。搜索结果取决于上游索引覆盖。',
    'Find public links on X or Douyin and try to resolve each one. Results depend on search index coverage.']
}

const lang = one('#language')
const requested = new URLSearchParams(location.search).get('lang')
let en = requested ? requested === 'en' : !navigator.language.startsWith('zh')
const selected = group => one(`#${group} [aria-pressed=true]`)
const pick = (parent, target) => {
  for (const option of parent.children) option.setAttribute('aria-pressed', option === target)
}

function renderTool() {
  const [name, args, command, cn, english] = examples[selected('choices').dataset.tool]
  one('#explain').textContent = en ? english : cn
  one('#snippet').textContent = selected('format').textContent === 'CLI'
    ? 'social-reader ' + command
    : JSON.stringify({name, arguments:args}, null, 2)
}

function renderSetup() {
  const [file, code, cn, english] = config[selected('clients').textContent]
  one('#filename').textContent = file
  one('#install').textContent = code
  one('#hint').textContent = en ? english : cn
}

function renderLanguage() {
  document.documentElement.lang = en ? 'en' : 'zh-CN'
  document.title = en ? 'Social Reader · Read beyond the link' : 'Social Reader · 让 AI 读懂链接里的声画'
  lang.textContent = en ? '中文' : 'English'
  lang.lang = en ? 'zh-CN' : 'en'
  for (const [key, attr] of [['en','textContent'], ['alt','alt'], ['label','ariaLabel']]) {
    for (const el of all(`[data-${key}]`)) {
      el.dataset.cn ??= el[attr]
      el[attr] = en ? el.dataset[key] : el.dataset.cn
    }
  }
  one('#manual').href = repo + (en ? '#readme' : '/blob/main/README.zh-CN.md')
  renderSetup()
  renderTool()
}
for (const group of all('#format, #choices, #clients')) {
  group.addEventListener('click', e => {
    const choice = e.target.closest('button')
    if (!choice) return
    pick(group, choice)
    if (group.id === 'clients') renderSetup()
    else renderTool()
  })
}
lang.hidden = false
lang.onclick = () => {
  en = !en
  renderLanguage()
  const url = new URL(location.href)
  url.searchParams.set('lang', en ? 'en' : 'zh')
  history.replaceState(null, '', url)
}
renderLanguage()

for (const button of all('.copy')) {
  let timer
  button.setAttribute('aria-live', 'polite')
  button.onclick = async () => {
    const code = document.getElementById(button.dataset.for)
    try {
      await navigator.clipboard.writeText(code.textContent)
      button.textContent = en ? 'Copied' : '已复制'
    } catch {
      const range = document.createRange()
      range.selectNodeContents(code)
      getSelection().removeAllRanges()
      getSelection().addRange(range)
      button.textContent = en ? 'Copy selection' : '请手动复制'
    }
    clearTimeout(timer)
    timer = setTimeout(() => { button.textContent = en ? 'Copy' : '复制' }, 1800)
  }
}

const video = one('video')
const strip = one('.strip')
let clip
async function seek(t) {
  video.pause()
  // Some static hosts ignore byte ranges. Buffer the 300 KB sample on the
  // first thumbnail click so an early seek works there, too.
  if (!video.seekable.length || video.seekable.end(0) < t) {
    clip ??= fetch(video.src).then(r => {
      if (!r.ok) throw new Error(r.status)
      return r.blob()
    }).then(blob => URL.createObjectURL(blob)).catch(() => video.src)
    const src = await clip
    if (src !== video.src) video.src = src
  }
  if (video.readyState >= HTMLMediaElement.HAVE_METADATA) {
    video.currentTime = t
  } else {
    video.onloadedmetadata = () => {
      video.onloadedmetadata = null
      video.currentTime = t
    }
    video.preload = 'auto'
  }
}

// The CLI output is a 3 × 2 contact sheet of 336 × 190 tiles, with 4px gutters.
for (const t of [1, 3, 5, 7, 9, 11]) {
  const button = document.createElement('button')
  const i = strip.children.length
  button.style.setProperty('--x', (4 + (i % 3) * 340) / 688 * 100 + '%')
  button.style.setProperty('--y', (4 + Math.floor(i / 3) * 194) / 202 * 100 + '%')
  button.setAttribute('aria-pressed', 'false')
  button.appendChild(document.createElement('span')).textContent = '0:' + String(t).padStart(2, '0')
  button.onclick = () => {
    seek(t)
    pick(strip,button)
  }
  strip.appendChild(button)
}
strip.hidden = false
video.ontimeupdate = () => pick(strip, strip.children[Math.min(5,Math.floor(video.currentTime/2))])
new IntersectionObserver(([entry]) => {
  if (!entry.isIntersecting) video.pause()
}).observe(video)
