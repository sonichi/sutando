/** Preload for a spawned voice agent: Gemini sockets go to GOOGLE_FAKE_PORT, the turn check answers from here, no other request leaves the process. */
import { appendFileSync } from 'node:fs';
import net from 'node:net';
import tls from 'node:tls';

tls.connect = () => net.connect(Number(process.env.GOOGLE_FAKE_PORT), '127.0.0.1');
globalThis.fetch = async (url, init) => {
	if (!String(url).includes(':generateContent')) throw new Error('offline test');
	const prompt = JSON.parse(init.body).contents[0].parts[0].text;
	appendFileSync(`${process.env.SUTANDO_WORKSPACE}/prompts.txt`, `${prompt}\n`);
	const said = prompt.split('What the user just said:\n')[1];
	const verdict = said ? { action: 'work', task: `Checked: ${said.trim()}` } : { action: 'submit' };
	return new Response(JSON.stringify({ candidates: [{ content: { parts: [{ text: JSON.stringify(verdict) }] } }] }));
};
