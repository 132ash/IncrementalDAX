# Introduction

# Background and Motivation

## Agent Sandbox and RL rollout
介绍为什么Agent需要sandbox，以及现在主流sandbox为了快速C/R采用多层的block FS

RL rollout场景形成分叉搜索

## Memory Bottleneck for Agent: Page Cache
说明内存是Agent Sandbox的主要瓶颈（AgentCgroup等）

内存分为私有和Cache。Page Cache成为重要瓶颈（给出数据/moti实验，说明page cache占多少）

## Limits of Existing Mechanisms
blk(OverlayBD)：子分支间的重复page cache。即使通过DIRECTIO消除double page cache，多分支间的子沙箱也存在冗余page cache。可以使用RAM 镜像中的page cache COW，但分叉前不清除则存在冗余（moti：多少冗余）；清除则子分支又会重新建立相同cache（moti：重复情况）。

pmem：纯DAX pmem文件存在问题（什么问题？）。一个解法是pmem基础镜像并使用blk上层。但是途中的私有写会退化到blk（moti：这种私有写有多少），遭遇和blk一样的问题

## Insight and Challenges

insight：checkpoint时封存为不可变层，基于这个不可变层做DAX，直接按文件身份共享。根本上避免退化到blk，避免page cache重复

### Challenges of Incremental Sharing

几个主要挑战

# IDAX Overview

## Architecture and Workflow 
大致介绍我们增量共享的整体架构和流程

## Solutions to Challenges
几个具体挑战，每个对应一或多节设计

# IDAX Design

多个主要技术点

# Implemention
具体工程实现可以说的点

# Evaluation
几个问题，每个对应一节实验

## Evaluation Setup

## Overall Performance
6个workload，每个三组rollout图。对比AgentENV、E2B、TrEnv-X（我们实现的仅基础镜像共享）、IDAX

## Scalability and Density
饱和混合部署多个rollout图，对比AgentENV、TrEnv-X和IDAX的集群吞吐和部署密度

## Sensitive Analysis and Case Study
IDAX的可调参数分析（两个主要参数，需要在设计中有对应）。对比AgentENV清缓存/不清缓存两种

应用形态分析（手搓benchmark），读写比例/分叉形态

## Ablation Study
从AgentENV开始逐步加上我们的主要设计，选取三个代表rollout图逐步对比

## Applicability Deployment
开启/关闭我们的GC，长程任务中的内存消耗对比

对比AgentENV和我们的checkpoint/restore，以及模型推理时间，证明我们不会影响实际部署

# Related Work