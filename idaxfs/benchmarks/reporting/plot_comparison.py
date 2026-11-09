#!/usr/bin/env python3
"""Export the measured comparison as SVG/PDF with observed ranges, not CI."""
import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    data = json.loads(args.input.read_text())
    colors = ['#176b9b', '#d57828']
    plt.rcParams.update({'font.size': 10, 'axes.spines.top': False, 'axes.spines.right': False,
                         'svg.hashsalt': 'idax-20261109', 'pdf.fonttype': 42})
    fig, axes = plt.subplots(2, 2, figsize=(13, 9), layout='constrained')
    for ax in axes.flat:
        ax.set_axisbelow(True)
        ax.grid(axis='y', alpha=.18)
    def bars(ax, positions, groups, key, width, color, label, scale=1):
        values = [g['values'][key] for g in groups]
        y = np.array([v['median']/scale for v in values])
        error = np.array([[v['median']-v['minimum'] for v in values],
                          [v['maximum']-v['median'] for v in values]])/scale
        ax.bar(positions, y, width, color=color, label=label, yerr=error, capsize=3)
    first = [data['groups'][f'current/{system}/{variant}/4096/durable/shared/checkpoint/none']
             for system,variant in [('idax','mapped'),('idax','pool-huge'),('idax','hot'),('overlaybd','mapped'),('overlaybd','hot')]]
    x=np.arange(len(first)); ax=axes[0,0]
    bars(ax,x-.18,first,'preparation_ms',.35,'#6b957b','Explicit preparation')
    bars(ax,x+.18,first,'write_ms',.35,colors[0],'Timed write')
    ax.set_xticks(x,['IDAX\ndemand','IDAX\nprepared','IDAX\nrepeat','OverlayBD\nfirst','OverlayBD\nrepeat'])
    ax.set_ylabel('Milliseconds (lower is better)')
    ax.set_title('A  256 MiB, 4 KiB pwrite',loc='left',weight='bold');ax.legend(frameon=False)
    stages=['shared','private-4m-per-vm','sealed-4m-per-vm','next-4m-per-vm']
    labels=['Shared','Private','Sealed P','Next Q']
    ax=axes[0,1];x=np.arange(4)
    for i,system in enumerate(('idax','overlaybd')):
        groups=[data['memory_groups'][f'{system}/4/{stage}'] for stage in stages]
        bars(ax,x+(i-.5)*.36,groups,'unique_cache_bytes',.35,colors[i],system.upper() if i==0 else 'OverlayBD',1<<20)
    ax.set_xticks(x,labels);ax.set_ylabel('MiB (PFN union)')
    ax.set_title('B  Four VMs: measured data / cache pages',loc='left',weight='bold');ax.legend(frameon=False)
    ax=axes[1,0]
    for i,system in enumerate(('idax','overlaybd')):
        groups=[]
        for stage in stages:
            values=[(r['values']['qemu_pss_bytes']+r['values']['backend_pss_bytes'])/(1<<20)
                    for r in data['memory_samples'] if r['system']==system and r['vms']==4 and r['stage']==stage]
            groups.append({'values':{'pss':dict(median=median(values),minimum=min(values),maximum=max(values))}})
        bars(ax,x+(i-.5)*.36,groups,'pss',.35,colors[i],system.upper() if i==0 else 'OverlayBD')
    ax.set_xticks(x,labels);ax.set_ylabel('MiB (QEMU + backend PSS)')
    ax.set_title('C  Four VMs: process memory, excluding controller',loc='left',weight='bold');ax.legend(frameon=False)
    ax=axes[1,1];x=np.arange(3)
    groups=[data['checkpoint_groups'][key] for key in
            ['idax/large-immediate/durable/2','overlaybd/large-immediate/durable/2','idax/large-immediate/memory/2']]
    bars(ax,x-.18,groups,'pause_wall_ms',.35,colors[0],'Application pause')
    bars(ax,x+.18,groups,'request_to_durable_ack_ms',.35,colors[1],'Request to durable ACK')
    ax.set_xticks(x,['IDAX\ndurable','OverlayBD\ndurable','IDAX\nmemory'])
    ax.set_ylabel('Milliseconds (separate intervals)')
    ax.set_title('D  256 MiB immediate checkpoint, generation 2',loc='left',weight='bold');ax.legend(frameon=False)
    fig.suptitle('P20 / OverlayBD — independent runs on 2026-11-09\nMedians with min–max ranges; 3 runs per condition',fontsize=14)
    args.output.mkdir(parents=True,exist_ok=True)
    metadata={'Title':'P20 / OverlayBD comparison','Creator':'plot_comparison.py',
              'Subject':'Evidence SHA256 '+hashlib.sha256(args.input.read_bytes()).hexdigest()}
    fig.savefig(args.output/'comparison.svg',metadata={'Title':metadata['Title'],'Description':metadata['Subject'],'Date':'2026-11-09'})
    fig.savefig(args.output/'comparison.pdf',metadata=metadata)
    fig.savefig(args.output/'comparison.png',dpi=160)
    print('Exported comparison.svg, comparison.pdf and comparison.png')


if __name__ == '__main__': main()
