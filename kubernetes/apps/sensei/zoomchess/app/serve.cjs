// Temporary guest gallery. No request path is used for filesystem access.
const {createServer} = require('node:http')
const {readFileSync} = require('node:fs')
const {randomBytes,createHash} = require('node:crypto')
const html = readFileSync(__dirname + '/index.html','utf8')
const styles = [...html.matchAll(/<style(?: [^>]*)?>([^<]*)<\/style>/g)]
  .map(([,css]) => "'sha256-" + createHash('sha256').update(css).digest('base64') + "'")
const routes = new Set(['/how-it-works','/schools','/pricing','/practice'])
const version = createHash('sha256').update(html).digest('hex').slice(0,12)
function respond(req,res) {
  const path = req.url.split('?')[0]
  const nonce = randomBytes(18).toString('base64')
  const headers = {
    'Content-Type':'text/html; charset=utf-8',
    'X-ZoomChess-Review':version,
    'X-Robots-Tag':'noindex, nofollow',
    'Cache-Control':'private, no-store, no-transform',
    'X-Content-Type-Options':'nosniff',
    'X-Frame-Options':'DENY',
    'Referrer-Policy':'no-referrer',
    'Strict-Transport-Security':'max-age=63072000; includeSubDomains',
    'Permissions-Policy':'camera=(), microphone=(), geolocation=()',
    'Content-Security-Policy':[
      "default-src 'none'", "script-src 'nonce-" + nonce + "'",
      "style-src " + styles.join(' '), "style-src-attr 'unsafe-inline'",
      "img-src 'self' data:", "font-src data:", "frame-src 'self' about:",
      "base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'"
    ].join('; ')
  }
  let status=200, body=''
  if (!['GET','HEAD'].includes(req.method)) {
    status=405
    headers.Allow='GET, HEAD'
  } else if (path==='/' || path==='/index.html') {
    body=html.replace('<script>','<script nonce="'+nonce+'">')
  } else if (routes.has(path)) {
    status=302
    headers.Location='/#6'+path
  } else if (path==='/robots.txt') {
    headers['Content-Type']='text/plain; charset=utf-8'
    body='User-agent: *\nDisallow: /\n'
  } else {
    status=404
    body='Not found'
  }
  res.writeHead(status,headers)
  res.end(req.method==='HEAD'?'':body)
}
if (require.main===module) createServer(respond).listen(3000,'0.0.0.0')
module.exports=respond
