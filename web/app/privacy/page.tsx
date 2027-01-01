import { documentMetadata } from '@/lib/public-metadata';
import { readUiLanguage } from '../ui-language-server';
import { PrivacyBody } from '../components/privacy-body';
import { privacyMsg } from './messages';

export async function generateMetadata() {
  const p = privacyMsg(await readUiLanguage());
  return documentMetadata(p.title, p.description, '/privacy');
}
export default function Privacy() {
  return <PrivacyBody />;
}
