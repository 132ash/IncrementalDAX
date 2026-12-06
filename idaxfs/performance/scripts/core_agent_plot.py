#!/usr/bin/env python3
"""Create a standalone ratio figure from the completed normal measurements."""
import csv
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

DATA = Path(__file__).resolve().parents[1]/'data'


def main():
    rows = list(csv.DictReader((DATA/'summary.csv').open()))
    metrics = [('tools_sum_ms','Tool time'),('tools_cpu_sum_ms','Tool CPU'),
               ('pfn_union_mib','Total memory'),('file_data_cache_union_mib','File cache'),
               ('restore_mean_ms','Restore'),('checkpoint_sum_ms','FS + sharing'),
               ('save_total_sum_ms','Full save')]
    from core_agent_current import CURRENT, MATRIX, CASES
    panels = [(CURRENT, 'Current implementation: Round 3 / 2026-12-04',
               [(7,t,s) for t,s in CASES]),
              (MATRIX, 'Full matrix: 2026-12-02 implementation',
               [(count,task,strategy) for count in [4,7]
                for task in ['prettier-6604','sphinx-7590','xarray-6992']
                for strategy in ['grpo','bpo','tvcache-parallel']])]
    values_by_panel = []
    for series, _, cases in panels:
        values = np.full((len(cases),len(metrics)), np.nan)
        for index,(count,task,strategy) in enumerate(cases):
            for column,(metric,_) in enumerate(metrics):
                if strategy=='grpo' and metric in ['restore_mean_ms','checkpoint_sum_ms','save_total_sum_ms']:
                    continue
                selected={r['system']:r for r in rows if r['series']==series and int(r['rollout_count'])==count and
                          r['task']==task and r['strategy']==strategy and r['metric']==metric}
                assert set(selected)=={'IDAX','OverlayBD'} and all(int(r['n'])==2 for r in selected.values())
                values[index,column]=float(selected['IDAX']['median'])/float(selected['OverlayBD']['median'])
        values_by_panel.append(values)
    limit=max(1,np.ceil(max(np.nanmax(np.abs(np.log2(v))) for v in values_by_panel)*2)/2)
    fig,axes=plt.subplots(2,1,figsize=(12.2,12.5),height_ratios=[3,18],layout='constrained')
    fig.suptitle('IDAX / OverlayBD — two-run medians',fontsize=17)
    cmap=plt.get_cmap('RdBu_r').copy();cmap.set_bad('#eeeeee')
    for ax, (_, title, cases), values in zip(axes, panels, values_by_panel):
        logged=np.log2(values)
        picture=ax.imshow(logged,cmap=cmap,vmin=-limit,vmax=limit,aspect='auto')
        labels=[f'{count}  |  {task.split("-")[0].title()}  |  '+
                {'grpo':'GRPO','bpo':'BPO','tvcache-parallel':'TVCache'}[strategy]
                for count,task,strategy in cases]
        ax.set_xticks(range(len(metrics)),[label for _,label in metrics],fontsize=10)
        ax.xaxis.tick_top();ax.tick_params(axis='both',length=0,pad=9)
        ax.set_yticks(range(len(labels)),labels,fontsize=10)
        ax.set_title(title,fontsize=13,pad=37,loc='left')
        for row in range(len(cases)):
            for column in range(len(metrics)):
                value=values[row,column]
                color='white' if np.isfinite(value) and abs(logged[row,column])>limit*.58 else '#222222'
                ax.text(column,row,'—' if not np.isfinite(value) else f'{value:.2f}',
                        ha='center',va='center',fontsize=10,color=color)
        if len(cases)==18:
            ax.axhline(8.5,color='white',linewidth=4)
            for boundary in [2.5,5.5,11.5,14.5]:ax.axhline(boundary,color='white',linewidth=1.5)
        for spine in ax.spines.values():spine.set_visible(False)
    bar=fig.colorbar(picture,ax=axes,pad=.025,fraction=.035)
    ticks=np.arange(np.ceil(-limit),np.floor(limit)+1)
    bar.set_ticks(ticks,labels=[f'{2.0**tick:g}×' for tick in ticks]);bar.outline.set_visible(False)
    fig.savefig(DATA/'comparison.png',dpi=180,facecolor='white')
    fig.savefig(DATA/'comparison.svg',facecolor='white')
    plt.close(fig)


if __name__=='__main__':main()
