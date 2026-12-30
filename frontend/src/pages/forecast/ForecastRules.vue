<script setup lang="ts">
import { ref, watch } from 'vue';
import { request } from '@/api/request';
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue';
import StateView from '@/components/ui/StateView.vue';
import { useForecast, type Rule } from './forecast';

const props = defineProps<{ issue: { date: string; slot: number; experiment: string } }>();
const emit = defineEmits<{ changed: [] }>();
const { data, pending, error, retry } = useForecast<{ rules: Rule[] }>(() => ({
  path: 'rules', params: { experiment: props.issue.experiment },
}));
const active = ref('');
const enabled = ref(true);
const percent = ref<number | string>(0);
const busy = ref(false);
const failure = ref('');
function begin(rule: Rule) {
  active.value = rule.rule_id;
  enabled.value = rule.enabled;
  percent.value = +(rule.threshold * 100).toFixed(4);
  failure.value = '';
}
watch(
  () => props.issue,
  () => (active.value = ''),
);
async function save(rule: Rule) {
  if (busy.value || !rule.adjustable || !data.value) return;
  const threshold = Number(percent.value) / 100;
  if (!(threshold > 0 && threshold <= 1)) return;
  busy.value = true;
  failure.value = '';
  try {
    const response = await request<Rule>('/forecast/rules/' + rule.rule_id, props.issue, 'PUT', {
      threshold,
      enabled: enabled.value,
    });
    data.value = {
      rules: data.value.rules.map((item) => (item.rule_id === rule.rule_id ? response.data : item)),
    };
    active.value = '';
    emit('changed');
  } catch (cause) {
    failure.value = '修改失败 · ' + (cause as Error).message;
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <StateView v-if="error" state="error" compact :message="'规则数据不可用 · ' + error" @retry="retry" />
  <SkeletonBlock v-else-if="pending && !data" :lines="1" />
  <div v-else-if="!data" class="dim">读取规则中…</div>
  <div v-else class="rules">
    <form v-for="rule in data.rules" :key="rule.rule_id" @submit.prevent="save(rule)">
      <template v-if="active === rule.rule_id">
        <label
          ><input type="checkbox" v-model="enabled" />{{
            rule.rule_id === 'F-OVERLOAD' ? '过载' : '排队'
          }}</label
        >
        <label
          ><input
            type="number"
            aria-label="规则阈值百分比"
            required
            min="0.0001"
            max="100"
            step="any"
            v-model.number="percent"
          />
          %</label
        >
        <button type="submit" :disabled="busy">
          {{ busy ? '保存中' : '保存并重算' }}
        </button>
        <button
          type="button"
          :disabled="busy"
          @click="
            active = '';
            failure = '';
          "
        >
          取消
        </button>
      </template>
      <template v-else>
        <span :title="rule.description"
          >{{ rule.rule_id === 'F-OVERLOAD' ? '预测负荷 > 额定容量' : '预测充电车数 > 桩数' }} ×
          <b>{{ +(rule.threshold * 100).toFixed(4) }}%</b>
          {{ rule.enabled ? '' : '（已停用）' }}
        </span>
        <button v-if="rule.adjustable" type="button" :disabled="busy" @click.prevent="begin(rule)">
          调整
        </button>
      </template>
    </form>
    <small v-if="failure" class="error" role="alert">{{ failure }}</small>
  </div>
</template>
<style scoped>
.rules {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
  position: relative;
}
form {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  justify-content: space-between;
  font-size: var(--text-sm, 13px);
  padding: 6px 10px;
  border-radius: var(--radius-sm, 6px);
  background: var(--bg-rail);
  border: 1px solid var(--border-hairline);
}
label {
  display: flex;
  align-items: center;
  gap: 6px;
}
input {
  accent-color: var(--accent);
}
input[type='number'] {
  width: 76px;
  border: 1px solid var(--line);
  border-radius: 4px;
  padding: 4px 6px;
  background: var(--bg-card);
}
button {
  color: var(--accent);
  background: var(--accent-soft);
  font-weight: 600;
  padding: 5px 10px;
  font-size: var(--text-sm, 13px);
}
small.error {
  grid-column: 1 / -1;
  background: var(--danger-soft);
  padding: 6px 10px;
  border-radius: var(--radius-sm, 6px);
}

@media (max-width: 1023px) {
  .rules {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
