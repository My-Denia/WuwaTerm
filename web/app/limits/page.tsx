import { documentMetadata } from '@/lib/public-metadata';
import { readUiLanguage } from '../ui-language-server';
import { LimitsBody } from '../components/limits-body';
import { RuntimeProvider } from '@/lib/runtime-provider';
import { isSelfHosted } from '@/lib/ui-runtime';
import { limitsMsg } from './messages';

export async function generateMetadata() {
  const l = limitsMsg(await readUiLanguage());
  return documentMetadata(l.title, l.description, '/limits');
}
export default function Limits() {
  // Only a self-hosted instance shows its own live allowances here; the public page states the published ceilings.
  return <RuntimeProvider pool={isSelfHosted()}><LimitsBody /></RuntimeProvider>;
}
