const {test} = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = readFileSync(path.join(__dirname,"../src/polybot2other/static/managed-live.js"), "utf8");

test("优化版只保存自己的共用参数，监控显示后台确认值并拒绝旧快照覆盖", async () => {
  const id="MAIN_OPTIMIZED", nodes=new Map(), events={}, posted=[];
  const saved={stake_dollars:5, principal_dollars:100, max_open_trades:2, max_daily_loss:20};
  const fields=Object.keys(saved).map(setting=>({dataset:{setting}}));
  function snapshot(revision, rule) {
    return {available:true, enabled:true, settings:{revision, strategies:{
      MAIN:{enabled:false,stake_dollars:3}, [id]:{enabled:true,...rule}}},
      variants:[{variant_id:id,combo:"主账户（优化版）",execution:{state:"waiting",reason:"等待入场条件"},
        capital:{principal:rule.principal_dollars,spendable:68.75,max_order:rule.stake_dollars}}]};
  }
  const data={runtime:{managed_live:snapshot(1,saved)}};
  function node(key) {
    if(!nodes.has(key))nodes.set(key,{
      dataset:{}, children:[], classList:{toggle(){}}, closest(){return null;},
      querySelector:selector=>node(key+" "+selector),
      querySelectorAll(selector) {
        if(selector==="[data-execution-card]")return this.children;
        if((key+" "+selector).endsWith('[data-live-card="MAIN_OPTIMIZED"] input[data-setting]')) return fields;
        return [];
      },
      insertBefore(box) { this.children.push(box); },
    });
    return nodes.get(key);
  }
  const env=vm.createContext({
    window:{},latestStatus:data,accountScope:"main",EXIT_SETTLE_ID:"FORECAST_EXIT_SETTLE",
    document:{getElementById:node,createElement:()=>node("monitor"),body:node("body"),
      addEventListener:(event,fn)=>{events[event]=fn;},querySelectorAll:()=>[],querySelector:()=>null},
    isForecastPaperStrategy:()=>false,statusDeliveryAgeMs:()=>0,renderAll(){},setInterval(){},
    async fetch(url,request) {
      if(url==="/api/managed-live")return {ok:true,json:async()=>({control_token:"fixture"})};
      assert.equal(url,"/api/managed-live/settings");
      const body=JSON.parse(request.body);
      posted.push(body);
      return {ok:true,json:async()=>snapshot(2,body.strategies[id])};
    },
  });
  vm.runInContext(source,env);
  const ui=env.window.ManagedLiveUI;
  ui.render(data);
  const controls=node("managed-strategy-controls").innerHTML;
  assert.equal((controls.match(/data-setting="principal_dollars"/g)||[]).length,1);
  assert.match(controls,/主账户（优化版）策略本金上限/);
  const reason=node("monitor [data-execution-reason]");
  assert.match(reason.textContent,/每笔含费最多 \$5\.00/);
  const changes={...saved,stake_dollars:10,principal_dollars:172.35};
  for(const field of fields){
    field.value=String(changes[field.dataset.setting]);
    field.dataset.dirty="true";
  }
  ui.render(data);
  assert.match(reason.textContent,/每笔含费最多 \$5\.00/);
  await events.click({target:{closest:selector=>selector==="[data-live-save]"?{dataset:{liveSave:id}}:null}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(posted,[{strategies:{[id]:changes}}]);
  assert.match(node("managed-live-message").textContent,/模拟和实盘新开仓每笔含费最多 \$10\.00/);
  ui.render({runtime:{managed_live:snapshot(1,saved)}});
  assert.match(reason.textContent,/本金上限 \$172\.35，可用于开仓 \$68\.75，每笔含费最多 \$10\.00/);
  assert.equal(fields[0].value,10);
});
