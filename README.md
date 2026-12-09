# Predictive Resource-Aware Scheduling in Heterogeneous Distributed Systems

This project explores the design and evaluation of resource-aware task scheduling strategies in heterogeneous distributed computing environments.

The system builds upon a distributed experiment execution platform based on a **Coordinator/Worker architecture**, extended with static task analysis, resource monitoring and machine learning-based execution time prediction.

The main objective is to investigate how workload characteristics, runtime predictions and resource availability can be used to improve task scheduling efficiency compared to conventional scheduling strategies.

## System Overview

The platform consists of several interconnected components:

- **Coordinator:** Manages experiment submissions, task assignments, execution states and communication with worker nodes.
- **Workers:** Execute computational tasks on available machines and report execution progress and results.
- **Task Analyzer:** Performs static analysis of Python programs to extract relevant workload characteristics, including control structures, operations, library dependencies and input metadata.
- **Resource Monitoring:** Collects CPU and memory utilization data from participating machines.
- **Runtime Predictor:** Uses machine learning to estimate task execution times based on workload characteristics and resource information.
- **Scheduling Module:** Evaluates different task scheduling strategies using runtime predictions, resource constraints and system conditions.

## Workloads and Evaluation

The platform supports computational workloads including classical machine learning, reinforcement learning and numerical computations.

Scheduling strategies are evaluated using controlled experiments across different workload configurations and resource conditions. The evaluation focuses on:

- Total workload completion time (makespan)
- Task execution time and prediction accuracy
- CPU and memory utilization
- Scheduling overhead
- Performance compared to baseline scheduling strategies such as FIFO

## Technology Stack

- **C# / .NET** – distributed platform and scheduling components
- **Python** – task analysis, machine learning and computational workloads
- **SQLite** – persistent experiment state and execution records
- **HTTP APIs** – communication between distributed components
- **Git** – version-controlled source code analysis

## Project Goal

The project aims to provide an experimental framework for investigating prediction-guided and resource-aware scheduling in distributed systems, with an emphasis on heterogeneous workloads, practical execution constraints and reproducible performance evaluation.
