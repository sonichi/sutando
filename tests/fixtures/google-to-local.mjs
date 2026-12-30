/** Preload for a spawned voice agent: every Gemini socket goes to GOOGLE_FAKE_PORT and no HTTP request leaves the process. */
import net from 'node:net';
import tls from 'node:tls';

tls.connect = () => net.connect(Number(process.env.GOOGLE_FAKE_PORT), '127.0.0.1');
globalThis.fetch = async () => { throw new Error('offline test'); };
