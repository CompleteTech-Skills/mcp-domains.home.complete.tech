import type { AvailabilitySignal, ProviderStatus } from '../types.js';

export class RdapProvider {
  private bootstrap?: Promise<Map<string, string>>;

  private getBootstrap(): Promise<Map<string, string>> {
    this.bootstrap ??= (async () => {
      const response = await fetch('https://data.iana.org/rdap/dns.json', {
        headers: { 'User-Agent': this.userAgent, Accept: 'application/json' },
        signal: AbortSignal.timeout(15000),
      });
      if (!response.ok) throw new Error(`IANA RDAP bootstrap returned HTTP ${response.status}.`);
      const data = await response.json() as { services: [string[], string[]][] };
      const servers = new Map<string, string>();
      for (const [tlds, urls] of data.services) {
        const url = urls.find((value) => value.startsWith('https://')) ?? urls[0];
        if (url) for (const tld of tlds) servers.set(tld.toLowerCase(), url);
      }
      return servers;
    })();
    return this.bootstrap;
  }
  readonly status: ProviderStatus = {
    id: 'rdap',
    name: 'RDAP',
    configured: true,
    supportsEstimatedPricing: false,
    supportsExactLookup: true,
    supportsLivePurchase: false,
    notes: ['Public zero-config availability source.'],
  };

  constructor(private readonly userAgent: string) {}

  async checkAvailability(domains: string[]): Promise<AvailabilitySignal[]> {
    return Promise.all(
      domains.map(async (domain) => {
        try {
          const normalized = domain.toLowerCase().replace(/\.$/, '');
          const tld = normalized.split('.').at(-1) ?? '';
          const server = (await this.getBootstrap()).get(tld);
          if (!server) {
            return {
              source: 'rdap' as const,
              available: null,
              checkedAt: new Date().toISOString(),
              note: `No RDAP server in IANA bootstrap for .${tld}.`,
            };
          }
          const response = await fetch(`${server.replace(/\/$/, '')}/domain/${encodeURIComponent(normalized)}`, {
            headers: {
              'User-Agent': this.userAgent,
              Accept: 'application/json',
            },
            signal: AbortSignal.timeout(15000),
          });

          if (response.status === 404) {
            return {
              source: 'rdap' as const,
              available: true,
              checkedAt: new Date().toISOString(),
              note: 'RDAP returned 404 (domain not found).',
            };
          }

          if (response.ok) {
            return {
              source: 'rdap' as const,
              available: false,
              checkedAt: new Date().toISOString(),
              note: 'RDAP returned an existing registration object.',
            };
          }

          return {
            source: 'rdap' as const,
            available: null,
            checkedAt: new Date().toISOString(),
            note: `RDAP returned HTTP ${response.status}.`,
          };
        } catch (error) {
          return {
            source: 'rdap' as const,
            available: null,
            checkedAt: new Date().toISOString(),
            note: `RDAP lookup failed: ${error instanceof Error ? error.message : String(error)}`,
          };
        }
      })
    );
  }
}
