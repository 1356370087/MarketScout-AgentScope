// Transport used only by the upstream OIDC interaction pages.
export default async function request({ url, method = 'get', headers = {}, data }) {
  const response = await fetch(url, {
    method,
    credentials: 'same-origin',
    cache: 'no-store',
    headers: {
      ...(headers['X-CSRF-Token'] && { 'X-CSRF-Token': headers['X-CSRF-Token'] }),
      ...(data && { 'Content-Type': 'application/json' }),
    },
    body: data ? JSON.stringify(data) : undefined,
  })
  const body = await response.json()
  if (!response.ok || (body.code && body.code !== 200))
    throw new Error(body.msg || body.error_description || '身份请求失败')
  return body
}
