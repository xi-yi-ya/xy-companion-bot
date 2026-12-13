export async function initModelsUI({bridge,unwrap,node,busy,notice,table,dollars}) {
  const $=id=>document.getElementById(id);
  const efforts = ['low', 'medium', 'high'];
  const effortLabels = ['低 · Low', '中 · Medium', '高 · High'];
  const modelSelect = $('language-model');
  const slider = $('reasoning-effort');
  function updateSlider(){
    const label = effortLabels[Number(slider.value)];
    slider.setAttribute('aria-valuetext', label);
    $('reasoning-value').value = label;
    $('reasoning-control').hidden = modelSelect.value === 'deepseek';
  }
  async function load(){
    const data=unwrap(await bridge.apiGet('models'));
    modelSelect.value=data.settings.active;
    slider.value = Math.max(0, efforts.indexOf(data.settings.reasoning_effort));
    updateSlider();
    $('model-fallback').checked=data.settings.fallback;
    $('model-key-status').textContent=data.openai_key_configured?'OpenAI 密钥已配置（不会回显）':'尚未配置 OpenAI 密钥';
    const savedEffort = data.settings.active === 'deepseek' ? '' : ` · 思考 ${data.settings.reasoning_effort}`;
    $('model-active').textContent=`当前模型：${data.active_model}${savedEffort} · ${data.inflight?'有请求正在进行':'空闲'}${data.last_fallback?' · 最近回退：'+data.last_fallback.reason:''}`;
    $('model').textContent=data.active_model;
  }
  modelSelect.addEventListener('change', updateSlider);
  slider.addEventListener('input', updateSlider);
  $('save-model-key').onclick=()=>busy($('save-model-key'),async()=>{
    const field=$('openai-api-key');
    try {unwrap(await bridge.apiPost('models/key',{api_key:field.value}));}
    finally {field.value='';}
    await load();notice('OpenAI 密钥已加密保存；尚未发起模型请求。');
  });
  $('save-language-model').onclick=()=>busy($('save-language-model'),async()=>{
    unwrap(await bridge.apiPost('models',{
      active:modelSelect.value,
      fallback:$('model-fallback').checked,
      reasoning_effort:efforts[Number(slider.value)],
    }));
    await load();notice('模型设置已保存，从下一轮调用生效，重启后保留。');
  });
  $('refresh-language-model').onclick=()=>busy($('refresh-language-model'),load);
  await load();
}

export function renderModelUsage(data,{table,dollars}) {
  const n=v=>v==null?'未知':Number(v).toLocaleString();
  table('usage-requests',['模型 / 分类','缓存读 / 写 Token','推理 Token','首 Token / 总耗时 ms','按用量核算 USD','结果'],(data.recent_calls||[]).map(r=>[
    r.model+' / '+r.category,
    n(r.metering?.cache_read_tokens??r.cache_hit_tokens)+' / '+n(r.metering?.cache_write_tokens),
    n(r.metering?.reasoning_tokens), n(r.first_token_ms)+' / '+n(r.latency_ms),
    dollars(r.estimated_usd_low,r.estimated_usd_high),r.error||r.finish_reason||'未知'
  ]));
  table('usage-rounds',['轮次','模型','请求次数','已知费用 USD','费用未知的请求'],(data.rounds||[]).map(r=>[
    r.turn_id,r.models,r.calls,dollars(r.usd_low,r.usd_high),r.unknown_cost_calls
  ]));
}
