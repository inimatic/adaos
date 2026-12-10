// Loopback transport for check-inference-funding.py. The journal and scheduler
// are the compiled Root implementations. The provider and Redis mirror are local.
import {createHash, randomUUID} from 'node:crypto'
import {once} from 'node:events'
import {mkdir, readFile, realpath, writeFile} from 'node:fs/promises'
import {createServer} from 'node:https'
import path from 'node:path'
import {pathToFileURL} from 'node:url'

const [compiled, work] = process.argv.slice(2)
const moduleAt = name => import(pathToFileURL(path.resolve(compiled, name + '.js')))
const {RootLlmStorage} = await moduleAt('root-llm-storage')
const {RootLlmJobRuntime} = await moduleAt('root-llm-job-runtime')
const dir = path.join(await realpath(work), 'root-store')
await mkdir(dir)
await writeFile(path.join(dir, '.store-id'), 'qualification')
const store = new RootLlmStorage({root: dir, storeId: 'qualification', minFreeBytes: 0})
const values = new Map()
const mirror = {
  get: async key => values.get(key) ?? null,
  setEx: async (key, _ttl, value) => values.set(key, value),
  pTTL: async () => 60000,
  info: async () => 'used_memory:1024\nmaxmemory:1073741824\n',
  scan: async () => ({cursor: 0, keys: []}),
  eval: async () => 1,
}
const runtime = new RootLlmJobRuntime(store, mirror, 3600, {concurrency: 5})
await runtime.initialize()
let submissions = 0
await runtime.start(async id => {
  const record = await runtime.read(id)
  submissions++
  await runtime.write({...record, status: 'succeeded', finished_at: new Date().toISOString(),
    response: {output_text: 'managed finished', qualification_calls: submissions}})
})
const pem = name => readFile(path.join(work, name))
const server = createServer({
  ca: await pem('ca.pem'), cert: await pem('root.pem'), key: await pem('root-key.pem'),
  requestCert: true, rejectUnauthorized: true,
}, async (req, res) => {
  function reply(status, body) {
    res.writeHead(status, {'Content-Type': 'application/json', 'Cache-Control': 'private, no-store'})
    res.end(JSON.stringify(body))
  }
  try {
    const viewer = req.headers['x-adaos-inference-viewer']
    if (req.socket.getPeerCertificate().subject?.CN !== 'subnet:qualification' ||
        typeof viewer !== 'string' || !/^[a-f0-9]{64}$/.test(viewer)) return reply(403, {error: 'access'})
    const route = '/v1/hub/llm/jobs'
    if (req.method === 'POST' && req.url === route) {
      const chunks = []
      for await (const chunk of req) chunks.push(chunk)
      const body = JSON.parse(Buffer.concat(chunks).toString())
      const claim = await runtime.admit({schema: 'adaos.root.llm.job.v1', job_id: randomUUID(),
        request_id: body.request_id, status: 'queued', model: body.model,
        request_fingerprint: createHash('sha256').update(JSON.stringify(body)).digest('hex'),
        created_at: new Date().toISOString(), caller: {subnetId: 'qualification', viewer},
        payload: {api: 'responses'}, openai_payload: body})
      return reply(200, {job_id: claim.record.job_id, status: claim.record.status})
    }
    if (req.method === 'GET' && req.url.startsWith(route + '/')) {
      const record = await runtime.read(req.url.slice(route.length + 1))
      if (record?.caller?.viewer === viewer) {
        const row = record.status === 'succeeded' ? await store.hydrate(record, 'response') : record
        return reply(200, {job_id: row.job_id, status: row.status, response: row.response})
      }
    }
    return reply(404, {error: 'llm_job_not_found'})
  } catch (error) {
    console.error(error)
    return reply(500, {error: 'qualification_failed'})
  }
})
server.listen(0, '127.0.0.1')
await once(server, 'listening')
console.log('https://127.0.0.1:' + server.address().port)
process.stdin.resume()
process.stdin.on('end', () => {
  runtime.stop()
  server.closeAllConnections()
  server.close()
})
