<script setup lang="ts">
import { ref, watch } from 'vue';
import { request } from '@/api/request';
import { useForecast, type Rule } from './forecast';

const props = defineProps<{ issue: { date: string; slot: number } }>();
const emit = defineEmits<{ changed: [] }>();
const { data, error, retry } = useForecast<{ rules: Rule[] }>(() => ({
  path: 'rules',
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
  <div v-if="error" class="error">规则数据不可用 · {{ error }} <button @click="retry">重试</button></div>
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
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  position: relative;
}
form {
  display: flex;
  align-items: center;
  gap: 14px;
  justify-content: center;
  font-size: 16px;
}
form + form {
  border-left: 1px solid var(--line);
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
  width: 83px;
  border: 1px solid var(--line);
  border-radius: 4px;
  padding: 4px 5px;
  background: var(--panel);
}
button {
  color: var(--accent);
  background: #edf5f2;
  font-weight: 600;
  padding: 6px 10px;
}
small.error {
  position: absolute;
  bottom: 38px;
  left: 0;
  background: #ffeee8;
  padding: 7px;
}
</style>
