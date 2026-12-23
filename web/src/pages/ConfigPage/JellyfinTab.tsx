/** Jellyfin 的只读媒体库连接设置。 */
import { Database, Info } from 'lucide-react';
import { Field } from '@/components/app/Field';
import { Notice } from '@/components/app/Notice';
import { Panel } from '@/components/app/Panel';
import { Input } from '@/components/ui/input';
import type { ISecretStatus } from '@/lib/types';
import { obj, text, type Obj } from '@/lib/values';
import { SecretField } from './SecretField';

export function JellyfinTab({ config, setField, secrets, onSecrets }: {
  config: Obj;
  setField: (key: string, name: string, value: unknown) => void;
  secrets: ISecretStatus;
  onSecrets: (status: ISecretStatus) => void;
}) {
  const jellyfin = obj(config.jellyfin);
  return (
    <div className="space-y-5">
      <Notice tone="info" icon={Info}>
        CineDock 只读 Jellyfin 媒体库用于转存查重。保存后后台会自动同步，无需重启。API Key 仅保存在本机密钥文件中，不会显示在配置内容里。
      </Notice>
      <Panel icon={Database} title="Jellyfin 服务器" description="填写可从运行 CineDock 的设备访问的服务器地址和 API Key。" bodyClassName="p-4 sm:p-5">
        <div className="space-y-4">
          <Field label="服务器地址" hint="例如 http://192.168.1.20:8096；Docker 部署时可填写同一网络中的服务名。">
            <Input type="url" className="bg-card" placeholder="http://jellyfin:8096" value={text(jellyfin.url)}
              onChange={e => setField('jellyfin', 'url', e.target.value)} />
          </Field>
          <SecretField name="jellyfin_api_key" secrets={secrets} onSaved={onSecrets} placeholder="粘贴 Jellyfin API Key"
            hint="在 Jellyfin 管理面板的 API 密钥页面创建。保存后立即生效。" />
          <Field label="媒体库 ID（选填）" hint="逗号分隔。留空时查找此账号可见的所有电影与剧集媒体库。">
            <Input className="bg-card" placeholder="留空代表全部媒体库" value={text(jellyfin.library_ids)}
              onChange={e => setField('jellyfin', 'library_ids', e.target.value)} />
          </Field>
        </div>
      </Panel>
    </div>
  );
}
